"""Admin panel handlers."""

import asyncio
import csv
import functools
import html
import io
import json
import logging
import time
from datetime import datetime

from aiogram import F, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    TelegramObject,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.keyboards import (
    admin_coupon_detail_inline,
    admin_coupons_inline,
    admin_menu,
    admin_stats_export_inline,
    admin_sub_actions_inline,
    admin_ticket_detail_inline,
    admin_ticket_list_inline,
    admin_trial_app_detail_inline,
    admin_trial_apps_inline,
    admin_tutorial_detail_inline,
    admin_tutorials_inline,
    admin_user_services_inline,
    cancel_kb,
    complete_purchase_inline,
    make_reseller_confirm_inline,
    panel_actions_inline,
    panels_inline,
    payment_actions_inline,
    product_actions_inline,
    product_delete_confirm_inline,
    product_edit_menu_inline,
    products_admin_inline,
    renew_complete_inline,
    reseller_admin_detail_inline,
    reseller_complete_inline,
    reseller_delete_confirm_inline,
    reseller_plan_actions_inline,
    reseller_plan_delete_confirm_inline,
    reseller_plan_edit_menu_inline,
    reseller_plans_admin_inline,
    resellers_admin_inline,
    user_admin_card_inline,
    user_admin_card_inline_with_back,
    user_payments_admin_inline,
    users_list_inline,
    referral_broadcast_confirm_inline,
    admin_payment_gateways_inline,
    admin_payment_mode_switch_inline,
)
from bot.messages import t
from config import get_settings
from database import get_db
from services.cardgozar import CardGozarClient, CardGozarError, sanitize_callback_url
from services.xui_client import XUIClient
from utils.helpers import (
    build_sub_link_template,
    load_config_links,
    parse_positive_float,
    parse_positive_int,
)

logger = logging.getLogger(__name__)
router = Router()


class AdminFilter(BaseFilter):
    """Router-level security guard: guarantees that every message and callback
    in this router is processed ONLY if sent by a configured admin_id."""
    async def __call__(self, event: TelegramObject) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user and user.id in get_settings().admin_ids)


router.message.filter(AdminFilter())
router.callback_query.filter(AdminFilter())


class AdminPanelForm(StatesGroup):
    name = State()
    url = State()
    api_token = State()
    inbound_ids = State()
    sub_link_sample = State()


class AdminPanelEditInboundsForm(StatesGroup):
    panel_id = State()
    inbound_ids = State()


class AdminPanelSubLinkForm(StatesGroup):
    value = State()


class AdminProductForm(StatesGroup):
    name = State()
    panel_id = State()
    volume_gb = State()
    duration_days = State()
    price = State()


class AdminProductEditForm(StatesGroup):
    value = State()


class AdminChannelForm(StatesGroup):
    channel_id = State()
    invite_link = State()


class AdminMsgToUserForm(StatesGroup):
    text = State()


class AdminUserNoteForm(StatesGroup):
    text = State()


class AdminTicketReplyForm(StatesGroup):
    text = State()


class AdminBalanceAdjustForm(StatesGroup):
    amount = State()


class AdminFAQForm(StatesGroup):
    question = State()
    answer = State()


class AdminTutorialForm(StatesGroup):
    title = State()
    content = State()


class AdminCouponForm(StatesGroup):
    code_mode = State()       # 'manual' | 'random'
    code = State()
    discount_type = State()
    discount_value = State()
    usage_type = State()
    max_uses = State()


class AdminBroadcastForm(StatesGroup):
    text = State()


class AdminUserSearchForm(StatesGroup):
    query = State()


class AdminSettingsForm(StatesGroup):
    key = State()
    value = State()


class AdminTrialAppForm(StatesGroup):
    """افزودن نرم‌افزار جدید به لیست دانلود اکانت تست."""
    button_text = State()
    file = State()
    caption = State()


class AdminTrialAppEditForm(StatesGroup):
    """ویرایش یکی از فیلدهای یک نرم‌افزار موجود."""
    button_text = State()
    caption = State()
    file = State()


class AdminResellerPlanForm(StatesGroup):
    name = State()
    panel_id = State()
    volume_gb = State()
    duration_days = State()
    price = State()


class AdminResellerPlanEditForm(StatesGroup):
    value = State()


class AdminResellerEditForm(StatesGroup):
    value = State()


def admin_only(handler):
    """محدود می‌کنه که فقط ادمین‌ها بتونن این هندلر رو اجرا کنن. حتماً باید
    @functools.wraps داشته باشه — بدون اون، aiogram موقع تزریق وابستگی
    (state، is_admin، db_user و غیره) امضای واقعی هندلر رو نمی‌بینه و روی
    هر پارامتر اضافه‌ای که خودِ wrapper نگرفته کرش می‌کنه."""
    @functools.wraps(handler)
    async def wrapper(event, *args, **kwargs):
        user_id = event.from_user.id
        if user_id not in get_settings().admin_ids:
            if isinstance(event, Message):
                await event.answer(t("not_admin"))
            elif isinstance(event, CallbackQuery):
                await event.answer(t("not_admin"), show_alert=True)
            return
        return await handler(event, *args, **kwargs)
    return wrapper


@router.message(F.text == t("admin_menu"))
async def admin_panel(message: Message, state: FSMContext):
    if message.from_user.id not in get_settings().admin_ids:
        await message.answer(t("not_admin"))
        return
    await state.clear()
    await message.answer(t("admin_menu"), reply_markup=admin_menu())


@router.message(F.text == t("admin_stats"))
async def admin_stats(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    users = await db.get_all_users_count()
    subs = await db.get_active_subscriptions_count()
    panels = len(await db.get_panels(active_only=False))
    products = len(await db.get_products(active_only=False))
    pending = len(await db.get_pending_payments())
    revenue = await db.get_revenue_stats()

    lines = [
        "📊 آمار ربات\n",
        f"👥 کاربران: {users}",
        f"📦 سرویس‌های فعال: {subs}",
        f"🖥 پنل‌ها: {panels}",
        f"🏷 محصولات: {products}",
        f"💳 پرداخت در انتظار: {pending}\n",
        "💰 درآمد (از پرداخت‌های تاییدشده):",
        f"  امروز: {revenue['revenue_today']:,} تومان",
        f"  این هفته: {revenue['revenue_week']:,} تومان",
        f"  این ماه: {revenue['revenue_month']:,} تومان",
        f"  مجموع کل: {revenue['revenue_all_time']:,} تومان",
        f"  از این مقدار، سهم نمایندگی: {revenue['reseller_revenue_all_time']:,} تومان",
        f"  تعداد کل واریزی‌های تاییدشده: {revenue['approved_payments_count']}",
    ]
    if revenue["top_products"]:
        lines.append("\n🏆 پرفروش‌ترین محصولات:")
        for p in revenue["top_products"]:
            lines.append(f"  • {p['name']}: {p['sales_count']} فروش — {p['revenue']:,} تومان")

    await message.answer("\n".join(lines), reply_markup=admin_stats_export_inline())


@router.callback_query(F.data == "noop")
async def noop_callback(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(F.data == "export_users")
async def export_users_csv(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    users = await db.get_all_users_for_export()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "telegram_id", "username", "full_name", "phone", "balance",
                      "is_banned", "referred_by", "admin_note", "created_at"])
    for u in users:
        writer.writerow([
            u.get("id"), u.get("telegram_id"), u.get("username") or "", u.get("full_name") or "",
            u.get("phone") or "", u.get("balance"), u.get("is_banned"), u.get("referred_by") or "",
            (u.get("admin_note") or "").replace("\n", " "), u.get("created_at"),
        ])
    data = buf.getvalue().encode("utf-8-sig")  # BOM so Excel opens Persian text correctly
    filename = f"users_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    await callback.message.answer_document(
        BufferedInputFile(data, filename=filename), caption=f"📤 خروجی {len(users)} کاربر"
    )
    await callback.answer()


@router.callback_query(F.data == "export_payments")
async def export_payments_csv(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    payments = await db.get_all_payments_for_export()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "telegram_id", "username", "amount", "status", "payment_method",
                      "admin_note", "created_at"])
    for p in payments:
        writer.writerow([
            p.get("id"), p.get("telegram_id"), p.get("username") or "", p.get("amount"),
            p.get("status"), p.get("payment_method"), (p.get("admin_note") or "").replace("\n", " "),
            p.get("created_at"),
        ])
    data = buf.getvalue().encode("utf-8-sig")
    filename = f"payments_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    await callback.message.answer_document(
        BufferedInputFile(data, filename=filename), caption=f"📤 خروجی {len(payments)} پرداخت"
    )
    await callback.answer()


# --- Support tickets: admin side ---

@router.message(F.text == t("admin_tickets"))
async def admin_tickets_menu(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    tickets = await db.get_open_tickets()
    label = f"🎫 تیکت‌های باز/پاسخ‌داده‌نشده: {len(tickets)}" if tickets else "🎫 تیکت باز/پاسخ‌داده‌نشده‌ای نیست."
    await message.answer(label, reply_markup=admin_ticket_list_inline(tickets))


@router.callback_query(F.data == "aticket_list")
async def admin_ticket_list_cb(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    tickets = await db.get_open_tickets()
    label = f"🎫 تیکت‌های باز/پاسخ‌داده‌نشده: {len(tickets)}" if tickets else "🎫 تیکت باز/پاسخ‌داده‌نشده‌ای نیست."
    await callback.message.edit_text(label, reply_markup=admin_ticket_list_inline(tickets))
    await callback.answer()


async def _admin_ticket_detail_text(db, ticket: dict) -> str:
    msgs = await db.get_ticket_messages(ticket["id"])
    status_fa = {"open": "🟢 باز", "answered": "🔵 پاسخ داده‌شده", "closed": "⚪️ بسته‌شده"}
    who = f"@{ticket['username']}" if ticket.get("username") else (ticket.get("full_name") or ticket["telegram_id"])
    lines = [
        f"🎫 تیکت #{ticket['id']} — {status_fa.get(ticket['status'], ticket['status'])}",
        f"👤 {who} ({ticket['telegram_id']})",
        f"📝 موضوع: {ticket.get('subject') or '—'}\n",
    ]
    for m in msgs:
        who_msg = "👤 کاربر" if m["sender"] == "user" else "🛠 پشتیبانی"
        lines.append(f"{who_msg}:\n{m['text']}\n")
    return "\n".join(lines)


@router.callback_query(F.data.startswith("aticket_view:"))
async def admin_ticket_view(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    ticket_id = int(callback.data.split(":")[1])
    db = get_db()
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = await _admin_ticket_detail_text(db, ticket)
    await callback.message.edit_text(text, reply_markup=admin_ticket_detail_inline(ticket_id, ticket["status"]))
    await callback.answer()


@router.callback_query(F.data.startswith("aticket_reply:"))
async def admin_ticket_reply_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    ticket_id = int(callback.data.split(":")[1])
    db = get_db()
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await state.update_data(ticket_id=ticket_id)
    await state.set_state(AdminTicketReplyForm.text)
    await callback.message.answer(f"✍️ پاسخ برای تیکت #{ticket_id} را بنویسید:", reply_markup=cancel_kb())
    await callback.answer()


@router.message(AdminTicketReplyForm.text)
@admin_only
async def admin_ticket_reply_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    db = get_db()
    ticket = await db.get_ticket(ticket_id) if ticket_id else None
    if not ticket:
        await state.clear()
        await message.answer("این تیکت دیگر در دسترس نیست.", reply_markup=admin_menu())
        return
    reply_text = (message.text or "").strip()
    await db.add_ticket_message(ticket_id, "admin", reply_text)
    await db.set_ticket_status(ticket_id, "answered")
    await state.clear()
    await message.answer(f"✅ پاسخ شما به تیکت #{ticket_id} ارسال شد.", reply_markup=admin_menu())
    try:
        await message.bot.send_message(
            ticket["telegram_id"],
            f"🎫 پاسخ جدید روی تیکت #{ticket_id}:\n\n{reply_text}",
        )
    except Exception:
        pass

    # به بقیه‌ی ادمین‌ها هم اطلاع بده که این تیکت پاسخ داده شد — همراه با
    # متن پاسخ و اینکه کدوم ادمین جواب داده — تا از دوباره‌کاری و پاسخ‌های
    # همزمان جلوگیری بشه.
    replier_name = message.from_user.full_name or (
        f"@{message.from_user.username}" if message.from_user.username else str(message.from_user.id)
    )
    for admin_id in get_settings().admin_ids:
        if admin_id == message.from_user.id:
            continue
        try:
            await message.bot.send_message(
                admin_id,
                f"🎫 تیکت #{ticket_id} توسط {replier_name} پاسخ داده شد:\n\n{reply_text}",
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("aticket_close:"))
async def admin_ticket_close(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    ticket_id = int(callback.data.split(":")[1])
    db = get_db()
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await db.set_ticket_status(ticket_id, "closed")
    ticket = await db.get_ticket(ticket_id)
    text = await _admin_ticket_detail_text(db, ticket)
    await callback.message.edit_text(text, reply_markup=admin_ticket_detail_inline(ticket_id, "closed"))
    await callback.answer("🔒 تیکت بسته شد.")
    try:
        await callback.bot.send_message(
            ticket["telegram_id"], f"🔒 تیکت #{ticket_id} توسط پشتیبانی بسته شد."
        )
    except Exception:
        pass


# --- Panels ---
@router.message(F.text == t("admin_panels"))
async def admin_panels(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    panels = await db.get_panels(active_only=False)
    if not panels:
        await message.answer(
            "🖥 هیچ پنلی ثبت نشده.\nبرای افزودن: /add_panel",
            reply_markup=admin_menu(),
        )
        return
    await message.answer("🖥 پنل‌ها:", reply_markup=panels_inline(panels))


@router.message(Command("add_panel"))
async def add_panel_start(message: Message, state: FSMContext):
    if message.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminPanelForm.name)
    await message.answer("📝 نام پنل را وارد کنید:", reply_markup=cancel_kb())


@router.message(AdminPanelForm.name)
@admin_only
async def add_panel_name(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    await state.update_data(name=message.text.strip())
    await state.set_state(AdminPanelForm.url)
    await message.answer("🌐 آدرس پنل (مثال: https://panel.example.com):")


@router.message(AdminPanelForm.url)
@admin_only
async def add_panel_url(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    await state.update_data(url=message.text.strip().rstrip("/"))
    await state.set_state(AdminPanelForm.api_token)
    await message.answer("🔑 API Token (از Settings → Security → API Token):")


@router.message(AdminPanelForm.api_token)
@admin_only
async def add_panel_token(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    await state.update_data(api_token=message.text.strip())
    await state.set_state(AdminPanelForm.inbound_ids)
    await message.answer(
        "📋 IDهای Inbound را وارد کنید (با کاما جدا — مثال: 1,2,3):\n"
        "می‌توانید از دکمه Inbounds در لیست پنل‌ها IDها را ببینید."
    )


@router.message(AdminPanelForm.inbound_ids)
@admin_only
async def add_panel_inbounds(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    try:
        ids = [int(x.strip()) for x in message.text.split(",") if x.strip()]
    except ValueError:
        await message.answer("❌ فرمت نامعتبر. مثال: 1,2")
        return

    await state.update_data(inbound_ids=json.dumps(ids))
    await state.set_state(AdminPanelForm.sub_link_sample)
    await message.answer(
        "🔗 یک نمونه لینک سابسکریپشن از پنل خودتان (برای هر کلاینتی) کپی و اینجا ارسال کنید "
        "تا ربات بتواند لینک ساب صحیح برای کاربران بسازد.\n"
        "مثال: https://domain.com:2090/sub/abcdefgh12345678\n\n"
        "اگر لینک ساب ندارید یا نمی‌خواهید این قابلیت فعال باشد، علامت - را ارسال کنید."
    )


@router.message(AdminPanelForm.sub_link_sample)
@admin_only
async def add_panel_sub_link(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    text = (message.text or "").strip()
    sub_link_template = ""
    if text != "-":
        try:
            sub_link_template = build_sub_link_template(text)
        except ValueError as e:
            await message.answer(f"❌ {e}\nدوباره ارسال کنید یا - را بفرستید تا رد شود.")
            return

    data = await state.get_data()
    db = get_db()
    panel_id = await db.add_panel(
        data["name"],
        data["url"],
        data["api_token"],
        data["inbound_ids"],
    )
    if sub_link_template:
        await db.update_panel(panel_id, sub_link_template=sub_link_template)
    await state.clear()

    async with XUIClient(data["url"], data["api_token"]) as client:
        ok = await client.test_connection()
    status = "✅ اتصال موفق" if ok else "⚠️ اتصال ناموفق — تنظیمات را بررسی کنید"
    sub_status = "✅ لینک ساب تنظیم شد" if sub_link_template else "⚠️ لینک ساب تنظیم نشد"

    await message.answer(
        f"{t('panel_added')}\nID: {panel_id}\n{status}\n{sub_status}",
        reply_markup=admin_menu(),
    )


@router.callback_query(F.data.startswith("set_sublink:"))
@admin_only
async def set_sublink_start(callback: CallbackQuery, state: FSMContext):
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پیدا نشد", show_alert=True)
        return

    await state.update_data(panel_id=panel_id)
    await state.set_state(AdminPanelSubLinkForm.value)
    await callback.message.answer(
        "🔗 یک نمونه لینک سابسکریپشن از پنل کپی و ارسال کنید.\n"
        "مثال: https://domain.com:2090/sub/abcdefgh12345678",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminPanelSubLinkForm.value)
@admin_only
async def set_sublink_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    try:
        template = build_sub_link_template((message.text or "").strip())
    except ValueError as e:
        await message.answer(f"❌ {e}\nدوباره ارسال کنید یا لغو کنید.")
        return

    data = await state.get_data()
    db = get_db()
    await db.update_panel(data["panel_id"], sub_link_template=template)
    await state.clear()
    await message.answer("✅ لینک ساب پنل بروزرسانی شد.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("panel:"))
async def panel_detail(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = (
        f"🖥 {panel['name']}\n"
        f"🌐 {panel['url']}\n"
        f"📋 Inbounds: {panel['inbound_ids']}\n"
        f"🔗 لینک ساب: {'✅ تنظیم شده' if panel.get('sub_link_template') else '❌ تنظیم نشده'}\n"
        f"On-Hold: {'بله' if panel.get('on_hold') else 'خیر'}\n"
        f"وضعیت: {'فعال' if panel.get('is_active') else 'غیرفعال'}"
    )
    await callback.message.edit_text(text, reply_markup=panel_actions_inline(panel_id, bool(panel.get("is_active", 1))))
    await callback.answer()


@router.callback_query(F.data == "admin_panels_back")
@admin_only
async def admin_panels_back(callback: CallbackQuery):
    db = get_db()
    panels = await db.get_panels(active_only=False)
    await callback.message.edit_text("🖥 پنل‌ها:", reply_markup=panels_inline(panels))
    await callback.answer()


@router.callback_query(F.data.startswith("test_panel:"))
@admin_only
async def test_panel(callback: CallbackQuery):
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    async with XUIClient(panel["url"], panel["api_token"]) as client:
        try:
            status = await client.get_server_status()
            xray = status.get("xray", {}).get("state", "—")
            await callback.answer(f"✅ Xray: {xray}", show_alert=True)
        except Exception as e:
            await callback.answer(f"❌ {e}", show_alert=True)


@router.callback_query(F.data.startswith("inbounds:"))
@admin_only
async def list_inbounds(callback: CallbackQuery):
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    client = XUIClient(panel["url"], panel["api_token"])
    try:
        options = await client.list_inbound_options()
        lines = [f"ID {o['id']}: {o.get('remark', '')} ({o.get('protocol', '')})" for o in options]
        text = "📋 Inbounds:\n" + "\n".join(lines) if lines else "خالی"
        await callback.message.answer(text)
    except Exception as e:
        await callback.message.answer(f"❌ {e}")
    await callback.answer()


@router.callback_query(F.data.startswith("edit_inbounds:"))
async def edit_inbounds_start(callback: CallbackQuery, state: FSMContext):
    """شروع فلوی ویرایش Inbounds — نمایش لیست فعلی + درخواست ورودی جدید."""
    if callback.from_user.id not in get_settings().admin_ids:
        return
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پنل پیدا نشد", show_alert=True)
        return

    # پارس Inbounds فعلی برای نمایش
    try:
        current_ids = json.loads(panel["inbound_ids"]) if panel["inbound_ids"] else []
    except (json.JSONDecodeError, TypeError):
        current_ids = []

    # تلاش برای گرفتن لیست Inbounds از پنل (اگر اتصال برقرار باشد)
    live_list = ""
    try:
        async with XUIClient(panel["url"], panel["api_token"]) as client:
            options = await client.list_inbound_options()
            if options:
                lines = [f"  ID {o['id']}: {o.get('remark', '---')} ({o.get('protocol', '---')})" for o in options]
                live_list = "\n\n📡 Inbounds موجود در پنل:\n" + "\n".join(lines)
    except Exception:
        live_list = "\n\n⚠️ اتصال به پنل برقرار نشد — IDها را دستی وارد کنید."

    await state.update_data(panel_id=panel_id)
    await state.set_state(AdminPanelEditInboundsForm.inbound_ids)

    msg_text = (
        f"✏️ ویرایش Inbounds — پنل: {panel['name']}\n"
        f"📋 مقدار فعلی: {current_ids}"
        f"{live_list}\n\n"
        "IDهای جدید را با کاما وارد کنید:\n"
        "مثال: 54,81,83"
    )
    await callback.message.answer(msg_text, reply_markup=cancel_kb())
    await callback.answer()


@router.message(AdminPanelEditInboundsForm.inbound_ids)
@admin_only
async def edit_inbounds_save(message: Message, state: FSMContext):
    """ذخیره Inbounds جدید در دیتابیس."""
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    raw = (message.text or "").strip()
    # حذف bracket اگر کاربر به فرمت [54,81,83] وارد کرد
    raw = raw.strip("[]")

    try:
        ids = [int(x.strip()) for x in raw.split(",") if x.strip()]
        if not ids:
            raise ValueError
    except ValueError:
        await message.answer(
            "❌ فرمت نامعتبر. باید IDهای عددی با کاما باشد.\n"
            "مثال: 54,81,83"
        )
        return

    data = await state.get_data()
    panel_id = data["panel_id"]
    db = get_db()
    await db.update_panel(panel_id, inbound_ids=json.dumps(ids))
    await state.clear()

    panel = await db.get_panel(panel_id)
    success_text = (
        f"✅ Inbounds پنل «{panel['name']}» بروز شد.\n"
        f"📋 مقدار جدید: {ids}"
    )
    await message.answer(success_text, reply_markup=admin_menu())


@router.callback_query(F.data.startswith("del_panel:"))
@admin_only
async def del_panel(callback: CallbackQuery):
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.delete_panel(panel_id)
    await callback.message.edit_text("✅ پنل حذف شد.")
    await callback.answer()


@router.callback_query(F.data.startswith("panel_en:"))
async def enable_panel(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_panel(panel_id, is_active=1)
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = (
        f"🖥 {panel['name']}\n"
        f"🌐 {panel['url']}\n"
        f"📋 Inbounds: {panel['inbound_ids']}\n"
        f"🔗 لینک ساب: {'✅ تنظیم شده' if panel.get('sub_link_template') else '❌ تنظیم نشده'}\n"
        f"On-Hold: {'بله' if panel.get('on_hold') else 'خیر'}\n"
        f"وضعیت: فعال"
    )
    await callback.message.edit_text(text, reply_markup=panel_actions_inline(panel_id, True))
    await callback.answer("✅ پنل فعال شد.")


@router.callback_query(F.data.startswith("panel_dis:"))
async def disable_panel(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_panel(panel_id, is_active=0)
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = (
        f"🖥 {panel['name']}\n"
        f"🌐 {panel['url']}\n"
        f"📋 Inbounds: {panel['inbound_ids']}\n"
        f"🔗 لینک ساب: {'✅ تنظیم شده' if panel.get('sub_link_template') else '❌ تنظیم نشده'}\n"
        f"On-Hold: {'بله' if panel.get('on_hold') else 'خیر'}\n"
        f"وضعیت: 🚫 غیرفعال"
    )
    await callback.message.edit_text(text, reply_markup=panel_actions_inline(panel_id, False))
    await callback.answer("🚫 پنل غیرفعال شد.")


# --- Products ---
@router.message(F.text == t("admin_products"))
async def admin_products(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    products = await db.get_products(active_only=False)
    await message.answer("📦 محصولات:", reply_markup=products_admin_inline(products))


@router.callback_query(F.data == "admin_products_back")
@admin_only
async def admin_products_back(callback: CallbackQuery):
    db = get_db()
    products = await db.get_products(active_only=False)
    await callback.message.edit_text("📦 محصولات:", reply_markup=products_admin_inline(products))
    await callback.answer()


@router.callback_query(F.data == "add_product")
@admin_only
async def add_product_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminProductForm.name)
    await callback.message.answer("📝 نام محصول:", reply_markup=cancel_kb())
    await callback.answer()


@router.message(AdminProductForm.name)
@admin_only
async def add_product_name(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    await state.update_data(name=message.text.strip())
    db = get_db()
    panels = await db.get_panels()
    if not panels:
        await state.clear()
        await message.answer("❌ ابتدا یک پنل اضافه کنید.", reply_markup=admin_menu())
        return
    lines = "\n".join(f"{p['id']}: {p['name']}" for p in panels)
    await state.set_state(AdminProductForm.panel_id)
    await message.answer(f"🖥 ID پنل را انتخاب کنید:\n{lines}")


@router.message(AdminProductForm.panel_id)
@admin_only
async def add_product_panel(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    pid = parse_positive_int(message.text)
    if not pid:
        await message.answer("❌ ID نامعتبر")
        return
    await state.update_data(panel_id=pid)
    await state.set_state(AdminProductForm.volume_gb)
    await message.answer("📊 حجم (GB):")


@router.message(AdminProductForm.volume_gb)
@admin_only
async def add_product_volume(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    vol = parse_positive_float(message.text)
    if not vol:
        await message.answer("❌ مقدار نامعتبر")
        return
    await state.update_data(volume_gb=vol)
    await state.set_state(AdminProductForm.duration_days)
    await message.answer("⏱ مدت (روز):")


@router.message(AdminProductForm.duration_days)
@admin_only
async def add_product_days(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    days = parse_positive_int(message.text)
    if not days:
        await message.answer("❌ مقدار نامعتبر")
        return
    await state.update_data(duration_days=days)
    await state.set_state(AdminProductForm.price)
    await message.answer("💰 قیمت (تومان):")


@router.message(AdminProductForm.price)
@admin_only
async def add_product_price(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    price = parse_positive_int(message.text)
    if not price:
        await message.answer("❌ مقدار نامعتبر")
        return
    data = await state.get_data()
    db = get_db()
    pid = await db.add_product(
        data["name"],
        data["panel_id"],
        data["volume_gb"],
        data["duration_days"],
        price,
    )
    await state.clear()
    await message.answer(f"{t('product_added')}\nID: {pid}", reply_markup=admin_menu())


def _product_detail_text(product: dict) -> str:
    return (
        f"📦 {product['name']}\n"
        f"📊 {product['volume_gb']} GB / {product['duration_days']} روز\n"
        f"💰 {product['price']:,} تومان\n"
        f"📡 {product.get('panel_name', '')}\n"
        f"تست: {'بله' if product.get('is_trial') else 'خیر'}\n"
        f"وضعیت: {'✅ فعال' if product.get('is_active') else '🚫 غیرفعال'}"
    )


@router.callback_query(F.data.startswith("prod:"))
@admin_only
async def product_detail(callback: CallbackQuery):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        _product_detail_text(product),
        reply_markup=product_actions_inline(product),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("prod_en:"))
@admin_only
async def enable_product(callback: CallbackQuery):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_product(product_id, is_active=1)
    product = await db.get_product(product_id)
    await callback.message.edit_text(
        _product_detail_text(product),
        reply_markup=product_actions_inline(product),
    )
    await callback.answer("✅ محصول فعال شد.")


@router.callback_query(F.data.startswith("prod_dis:"))
@admin_only
async def disable_product(callback: CallbackQuery):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_product(product_id, is_active=0)
    product = await db.get_product(product_id)
    await callback.message.edit_text(
        _product_detail_text(product),
        reply_markup=product_actions_inline(product),
    )
    await callback.answer("🚫 محصول غیرفعال شد.")


@router.callback_query(F.data.startswith("prod_del_yes:"))
@admin_only
async def delete_product_confirmed(callback: CallbackQuery):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    try:
        await db.delete_product(product_id)
    except Exception:
        await callback.answer(
            "❌ این محصول سرویس یا سفارش فعالی دارد و قابل حذف کامل نیست. "
            "می‌توانید به جای آن آن را غیرفعال کنید.",
            show_alert=True,
        )
        return
    products = await db.get_products(active_only=False)
    await callback.message.edit_text("✅ محصول حذف شد.\n\n📦 محصولات:", reply_markup=products_admin_inline(products))
    await callback.answer()


@router.callback_query(F.data.startswith("prod_del_no:"))
@admin_only
async def delete_product_cancelled(callback: CallbackQuery):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        _product_detail_text(product),
        reply_markup=product_actions_inline(product),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("prod_del:"))
@admin_only
async def delete_product_ask(callback: CallbackQuery):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ آیا از حذف کامل محصول «{product['name']}» مطمئن هستید؟\n"
        "این عملیات قابل بازگشت نیست.",
        reply_markup=product_delete_confirm_inline(product_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("prod_edit:"))
@admin_only
async def edit_product_menu(callback: CallbackQuery):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        f"✏️ ویرایش محصول «{product['name']}»\nکدام فیلد را می‌خواهید ویرایش کنید؟",
        reply_markup=product_edit_menu_inline(product_id),
    )
    await callback.answer()


_EDIT_FIELD_PROMPTS = {
    "name": "📝 نام جدید را وارد کنید:",
    "volume_gb": "📊 حجم جدید را به GB وارد کنید:",
    "duration_days": "⏱ مدت جدید را به روز وارد کنید:",
    "price": "💰 قیمت جدید را به تومان وارد کنید:",
    "description": "📝 توضیحات جدید را وارد کنید:",
    "panel_id": "🖥 ID پنل جدید را وارد کنید (از لیست پنل‌ها):",
}


@router.callback_query(F.data.startswith("prod_editf:"))
@admin_only
async def edit_product_field_start(callback: CallbackQuery, state: FSMContext):
    _, product_id, field = callback.data.split(":")
    product_id = int(product_id)
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("پیدا نشد", show_alert=True)
        return

    prompt = _EDIT_FIELD_PROMPTS.get(field)
    if not prompt:
        await callback.answer("نامعتبر", show_alert=True)
        return

    if field == "panel_id":
        panels = await db.get_panels()
        lines = "\n".join(f"{p['id']}: {p['name']}" for p in panels)
        prompt = f"{prompt}\n{lines}"

    await state.update_data(product_id=product_id, field=field)
    await state.set_state(AdminProductEditForm.value)
    await callback.message.answer(prompt, reply_markup=cancel_kb())
    await callback.answer()


@router.message(AdminProductEditForm.value)
@admin_only
async def edit_product_field_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    data = await state.get_data()
    product_id = data["product_id"]
    field = data["field"]
    raw = (message.text or "").strip()

    if field == "volume_gb":
        value = parse_positive_float(raw)
        if value is None:
            await message.answer("❌ مقدار نامعتبر. دوباره وارد کنید:")
            return
    elif field in ("duration_days", "price", "panel_id"):
        value = parse_positive_int(raw)
        if value is None:
            await message.answer("❌ مقدار نامعتبر. دوباره وارد کنید:")
            return
    else:
        if not raw:
            await message.answer("❌ مقدار نمی‌تواند خالی باشد. دوباره وارد کنید:")
            return
        value = raw

    db = get_db()
    if field == "panel_id":
        panel = await db.get_panel(value)
        if not panel:
            await message.answer("❌ پنلی با این ID پیدا نشد. دوباره وارد کنید:")
            return

    await db.update_product(product_id, **{field: value})
    await state.clear()
    product = await db.get_product(product_id)
    await message.answer("✅ محصول بروزرسانی شد.", reply_markup=admin_menu())
    await message.answer(
        _product_detail_text(product),
        reply_markup=product_actions_inline(product),
    )


# --- Payments ---
@router.message(F.text == t("admin_payments"))
async def admin_payments(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    payments = await db.get_pending_payments()
    if not payments:
        await message.answer("💳 پرداخت در انتظار وجود ندارد.")
        return
    for p in payments:
        text = (
            f"💳 پرداخت #{p['id']}\n"
            f"👤 {p['telegram_id']} (@{p.get('username', '')})\n"
            f"💰 {p['amount']:,} تومان"
        )
        if p.get("receipt_file_id"):
            sent = await message.answer_photo(
                p["receipt_file_id"],
                caption=text,
                reply_markup=payment_actions_inline(p["id"], gateway_url=p.get("gateway_payment_url")),
            )
        else:
            sent = await message.answer(
                text,
                reply_markup=payment_actions_inline(p["id"], gateway_url=p.get("gateway_payment_url")),
            )
        await db.append_payment_notif_chat(p["id"], sent.chat.id, sent.message_id)


def _payment_status_text(payment: dict, status: str, admin_id: int) -> str:
    if status == "approved":
        who = f"ادمین {admin_id}" if admin_id else (payment.get("admin_note") or "تایید خودکار")
        return (
            f"✅ این پرداخت تأیید شد. ({who})\n"
            f"💰 مبلغ: {payment['amount']:,} تومان"
        )
    if status == "rejected":
        who = f"ادمین {admin_id}" if admin_id else (payment.get("admin_note") or "رد خودکار")
        return f"❌ این پرداخت رد شد. ({who})"
    return f"💳 وضعیت این پرداخت: {status}"


async def _finalize_payment_messages(bot, db, payment: dict, status_text: str):
    """Disable the approve/reject buttons on every admin's copy of this
    payment notification, so a second admin can no longer act on it."""
    chats = await db.get_payment_notif_chats(payment["id"])
    for item in chats:
        try:
            await bot.edit_message_caption(
                chat_id=item["chat_id"], message_id=item["message_id"], caption=status_text,
            )
        except Exception:
            try:
                await bot.edit_message_text(
                    status_text, chat_id=item["chat_id"], message_id=item["message_id"],
                )
            except Exception:
                pass


@router.callback_query(F.data.startswith("pay_ok:"))
async def pay_confirm(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        await callback.answer("⛔️ دسترسی ندارید.", show_alert=True)
        return
    payment_id = int(callback.data.split(":")[1])
    db = get_db()

    success, new_balance, payment, reason = await db.approve_manual_payment(payment_id, callback.from_user.id)
    if not payment:
        await callback.answer("پیدا نشد", show_alert=True)
        return

    if not success:
        fresh = await db.get_payment(payment_id) or payment
        await callback.answer("⏱ این پرداخت قبلاً بررسی و تأیید شده است.", show_alert=True)
        await _finalize_payment_messages(
            callback.bot, db, fresh,
            _payment_status_text(fresh, fresh["status"], fresh.get("handled_by") or 0),
        )
        return

    user = await db._fetchone("SELECT * FROM users WHERE id = ?", (payment["user_id"],))
    if user:
        text = f"✅ پرداخت تأیید شد.\n💰 موجودی: {new_balance:,} تومان"
        markup = None
        if payment.get("renew_sub_id"):
            text += f"\n\nحالا می‌توانید تمدید سرویس #{payment['renew_sub_id']} را تکمیل کنید 👇"
            markup = renew_complete_inline(payment["renew_sub_id"])
        elif payment.get("reseller_plan_id"):
            plan = await db.get_reseller_plan(payment["reseller_plan_id"])
            if plan:
                text += f"\n\nحالا می‌توانید خرید/تمدید نمایندگی «{plan['name']}» را تکمیل کنید 👇"
                markup = reseller_complete_inline(payment["reseller_plan_id"])
        elif payment.get("product_id"):
            product = await db.get_product(payment["product_id"])
            if product:
                text += f"\n\nحالا می‌توانید خرید «{product['name']}» را تکمیل کنید 👇"
                markup = complete_purchase_inline(payment["product_id"])
        try:
            await callback.bot.send_message(user["telegram_id"], text, reply_markup=markup)
        except Exception:
            pass

    await _finalize_payment_messages(
        callback.bot, db, payment,
        _payment_status_text(payment, "approved", callback.from_user.id),
    )
    try:
        from services.payment_notifier import notify_admins_payment_success
        await notify_admins_payment_success(callback.bot, db, payment_id)
    except Exception:
        logger.exception("Failed to notify admins of manual approval for #%s", payment_id)

    if reason == "recovered_and_credited":
        await callback.answer("✅ پرداخت بازیابی شد و موجودی کاربر با موفقیت شارژ گردید.", show_alert=True)
    else:
        await callback.answer("✅ تأیید شد و موجودی کاربر شارژ گردید.")


@router.callback_query(F.data.startswith("pay_no:"))
async def pay_reject(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        await callback.answer("⛔️ دسترسی ندارید.", show_alert=True)
        return
    payment_id = int(callback.data.split(":")[1])
    db = get_db()
    payment = await db.get_payment(payment_id)
    if not payment:
        await callback.answer("پیدا نشد", show_alert=True)
        return

    claimed = await db.claim_payment(payment_id, "rejected", callback.from_user.id)
    if not claimed:
        fresh = await db.get_payment(payment_id)
        await callback.answer("⏱ این پرداخت قبلاً بررسی شده (توسط ادمین دیگر یا تایید خودکار پیامک بانکی).", show_alert=True)
        await _finalize_payment_messages(
            callback.bot, db, fresh,
            _payment_status_text(fresh, fresh["status"], fresh.get("handled_by") or 0),
        )
        return

    user = await db._fetchone("SELECT * FROM users WHERE id = ?", (payment["user_id"],))
    if user:
        try:
            await callback.bot.send_message(user["telegram_id"], t("payment_rejected"))
        except Exception:
            pass

    await _finalize_payment_messages(
        callback.bot, db, payment,
        _payment_status_text(payment, "rejected", callback.from_user.id),
    )
    await callback.answer("❌ رد شد.")


# --- Users ---
async def _render_user_card(db, tid: int):
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        return None, None
    subs = await db.get_user_subscriptions(user["id"])
    active = [s for s in subs if s["status"] == "active"]
    name = html.escape(user.get("full_name") or "—")
    username = f"@{html.escape(user['username'])}" if user.get("username") else "—"
    banned = bool(user.get("is_banned"))
    text = (
        f"👤 کاربر {tid}\n"
        f"نام: {name}\n"
        f"یوزرنیم: {username}\n"
        f"💰 موجودی: {user['balance']:,} تومان\n"
        f"📦 سرویس‌های فعال: {len(active)} (کل: {len(subs)})\n"
        f"وضعیت: {'🚫 بن‌شده' if banned else '✅ فعال'}"
    )
    if user.get("admin_note"):
        text += f"\n📝 یادداشت: {html.escape(user['admin_note'])}"
    reseller = await db.get_reseller_by_user(user["id"])
    reseller_id = reseller["id"] if reseller else None
    if reseller:
        text += "\n🤝 نماینده: بله"
    markup = user_admin_card_inline(tid, banned, reseller_id=reseller_id)
    return text, markup


_USERS_PER_PAGE = 10


async def _send_users_page(target, page: int, search: str = "", edit: bool = False):
    """رندر یک صفحه از لیست کاربران — target می‌تواند Message یا CallbackQuery باشد."""
    db = get_db()
    total = await db.get_all_users_count(search=search)
    total_pages = max(1, -(-total // _USERS_PER_PAGE))  # ceil division
    page = max(1, min(page, total_pages))
    users = await db.get_users_page(page, _USERS_PER_PAGE, search=search)

    search_label = f" | جستجو: «{search}»" if search else ""
    text = (
        f"👥 لیست کاربران{search_label}\n"
        f"تعداد کل: {total} نفر | صفحه {page} از {total_pages}"
    )
    markup = users_list_inline(users, page, total_pages, search=search)

    if edit:
        msg = target.message if hasattr(target, "message") else target
        await msg.edit_text(text, reply_markup=markup)
    else:
        msg = target if isinstance(target, Message) else target.message
        await msg.answer(text, reply_markup=markup)


@router.message(F.text == t("admin_users"))
async def admin_users_info(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    await _send_users_page(message, page=1)


@router.callback_query(F.data.startswith("ulist_page:"))
async def ulist_page(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    parts = callback.data.split(":", 2)
    page = int(parts[1])
    search = parts[2] if len(parts) > 2 else ""
    await _send_users_page(callback, page=page, search=search, edit=True)
    await callback.answer()


@router.callback_query(F.data == "ulist_noop")
@admin_only
async def ulist_noop(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(F.data == "ulist_search")
async def ulist_search_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminUserSearchForm.query)
    await callback.message.answer(
        "🔍 عبارت جستجو را وارد کنید:\n"
        "(آیدی عددی، یوزرنیم یا نام کاربر)",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminUserSearchForm.query)
@admin_only
async def ulist_search_do(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    query = (message.text or "").strip()
    await state.clear()
    await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
    await _send_users_page(message, page=1, search=query)


@router.callback_query(F.data.startswith("ulist_view:"))
async def ulist_view_user(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    parts = callback.data.split(":")
    tid = int(parts[1])
    back_page = int(parts[2]) if len(parts) > 2 else 1
    search = parts[3] if len(parts) > 3 else ""
    db = get_db()
    text, _ = await _render_user_card(db, tid)
    if not text:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        return
    user = await db.get_user_by_telegram_id(tid)
    banned = bool(user.get("is_banned")) if user else False
    reseller = await db.get_reseller_by_user(user["id"]) if user else None
    reseller_id = reseller["id"] if reseller else None
    await callback.message.edit_text(
        text,
        reply_markup=user_admin_card_inline_with_back(
            tid, banned, back_page=back_page, reseller_id=reseller_id, search=search
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("uadm_pays:"))
@router.callback_query(F.data.startswith("uadm_pays_pg:"))
async def uadm_user_payments(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    parts = callback.data.split(":")
    is_pg = parts[0] == "uadm_pays_pg"
    if is_pg:
        # uadm_pays_pg:{tid}:{page}:{back_page}:{search}
        tid = int(parts[1])
        page = int(parts[2]) if len(parts) > 2 else 1
        back_page = int(parts[3]) if len(parts) > 3 else 1
        search = parts[4] if len(parts) > 4 else ""
    else:
        # uadm_pays:{tid} or uadm_pays:{tid}:{back_page}:{search}
        tid = int(parts[1])
        page = 1
        back_page = int(parts[2]) if len(parts) > 2 else 1
        search = parts[3] if len(parts) > 3 else ""

    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await callback.answer("کاربر پیدا نشد.", show_alert=True)
        return

    PER_PAGE = 5
    total_payments = await db.get_user_payments_count(user["id"])
    total_pages = max(1, -(-total_payments // PER_PAGE))
    page = max(1, min(page, total_pages))
    offset = (page - 1) * PER_PAGE

    payments = await db.get_user_payments(user["id"], limit=PER_PAGE, offset=offset)

    full_name = html.escape(user.get("full_name") or "—")
    uname = user.get("username")
    username_str = f"@{html.escape(uname)}" if uname else "— (ندارد)"

    approved_row = await db._fetchone(
        "SELECT COALESCE(SUM(amount), 0) as s, COUNT(*) as c FROM payments WHERE user_id = ? AND status = 'approved'",
        (user["id"],)
    )
    approved_sum = approved_row["s"] if approved_row else 0
    approved_cnt = approved_row["c"] if approved_row else 0

    status_emojis = {
        "approved": "✅ تأیید شده",
        "pending": "⏳ در انتظار",
        "rejected": "❌ رد شده",
        "expired": "⏰ منقضی شده",
        "cancelled": "🚫 لغو شده",
    }
    method_names = {
        "cardgozar": "🚀 درگاه کارت‌گذر",
        "card": "💳 کارت به کارت دستی",
        "auto_card": "🤖 پیامک بانکی",
        "balance": "💰 کیف پول",
    }

    lines = [
        f"💳 <b>تاریخچه پرداختی‌های کاربر</b>\n",
        f"👤 <b>کاربر:</b> {full_name} ({username_str})",
        f"🆔 <b>چت‌آیدی تلگرام:</b> <code>{tid}</code>",
        f"💰 <b>موجودی فعلی:</b> {user['balance']:,} تومان",
        f"📊 <b>آمار کل:</b> {total_payments} تراکنش ({approved_cnt} موفق به مبلغ {approved_sum:,} تومان)\n",
        "────────────────────",
    ]

    if not payments:
        lines.append("<i>هیچ پرداختی برای این کاربر ثبت نشده است.</i>")
    else:
        for p in payments:
            st = status_emojis.get(p.get("status"), p.get("status"))
            m = method_names.get(p.get("payment_method"), p.get("payment_method"))
            amt = p.get("amount") or 0

            if p.get("product_name"):
                purpose = f"خرید سرویس {p['product_name']}"
            elif p.get("product_id"):
                purpose = f"خرید محصول #{p['product_id']}"
            elif p.get("renew_sub_id"):
                purpose = f"تمدید سرویس #{p['renew_sub_id']}"
            elif p.get("reseller_plan_name"):
                purpose = f"نمایندگی {p['reseller_plan_name']}"
            elif p.get("reseller_plan_id"):
                purpose = f"نمایندگی #{p['reseller_plan_id']}"
            else:
                purpose = "افزایش موجودی"

            p_lines = [
                f"🔹 <b>پرداخت #{p['id']}</b> — <b>{amt:,} تومان</b>",
                f"• <b>وضعیت:</b> {st} | <b>روش:</b> {m}",
                f"• <b>بابت:</b> {purpose}",
            ]

            if p.get("payment_method") == "cardgozar" or p.get("gateway_payment_url") or p.get("gateway_ref_id"):
                ref = p.get("gateway_ref_id") or ""
                track = p.get("gateway_tracking_code") or ""
                card_p = p.get("gateway_payer_card") or ""
                gw_url = p.get("gateway_payment_url") or ""
                gw_details = []
                if ref:
                    gw_details.append(f"پیگیری: <code>{html.escape(ref)}</code>")
                if track:
                    gw_details.append(f"شناسه واریز: <code>{html.escape(track)}</code>")
                if card_p:
                    gw_details.append(f"کارت: <code>{html.escape(card_p)}</code>")
                if gw_details:
                    p_lines.append(f"• <b>درگاه:</b> {' | '.join(gw_details)}")
                if gw_url:
                    p_lines.append(f"• <b>لینک پرداخت:</b> {gw_url}")

            if p.get("coupon_code"):
                p_lines.append(f"• <b>کوپن:</b> <code>{html.escape(p['coupon_code'])}</code>")

            if p.get("created_at"):
                p_lines.append(f"• <b>زمان:</b> <code>{p['created_at']}</code>")

            if p.get("admin_note"):
                p_lines.append(f"• 📝 یادداشت: <i>{html.escape(p['admin_note'])}</i>")

            lines.append("\n".join(p_lines))
            lines.append("────────────────────")

    text = "\n".join(lines)
    markup = user_payments_admin_inline(
        tid=tid,
        payments=payments,
        back_page=back_page,
        search=search,
        page=page,
        total_pages=total_pages,
    )
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        await callback.message.answer(text, reply_markup=markup, parse_mode="HTML")
    await callback.answer()


@router.message(Command("user"))
async def admin_user_lookup(message: Message, is_admin: bool):
    if not is_admin:
        return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("استفاده: /user [telegram_id]")
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await message.answer("ID نامعتبر")
        return
    db = get_db()
    text, markup = await _render_user_card(db, tid)
    if not text:
        await message.answer("کاربر پیدا نشد")
        return
    await message.answer(text, reply_markup=markup)


@router.message(Command("addbalance"))
async def admin_add_balance(message: Message, is_admin: bool):
    if not is_admin:
        return
    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("استفاده: /addbalance [telegram_id] [amount]")
        return
    try:
        tid = int(parts[1])
        amount = int(parts[2])
    except ValueError:
        await message.answer("مقادیر نامعتبر")
        return
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await message.answer("کاربر پیدا نشد")
        return
    new_bal = await db.update_user_balance(user["id"], amount)
    await message.answer(f"✅ موجودی جدید: {new_bal:,} تومان")
    try:
        await message.bot.send_message(
            tid, f"💰 موجودی شما {amount:+,} تومان تغییر کرد.\nموجودی: {new_bal:,} تومان"
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("uadm_refresh:"))
async def uadm_refresh(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    text, markup = await _render_user_card(db, tid)
    if not text:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data.startswith("uadm_ban:"))
async def uadm_ban(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        return
    await db.set_user_banned(user["id"], True)
    text, markup = await _render_user_card(db, tid)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer("🚫 کاربر بن شد.")
    try:
        await callback.bot.send_message(tid, "🚫 دسترسی شما به این ربات توسط مدیریت مسدود شد.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("uadm_unban:"))
async def uadm_unban(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        return
    await db.set_user_banned(user["id"], False)
    text, markup = await _render_user_card(db, tid)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer("✅ کاربر آن‌بن شد.")
    try:
        await callback.bot.send_message(tid, "✅ دسترسی شما به ربات مجدداً فعال شد.")
    except Exception:
        pass


# پیش‌فرض‌های تبدیل دستی کاربر به نماینده از داخل کارت کاربر — این مقادیر
# بعد از ساخت از همان صفحه‌ی «مدیریت نماینده‌ها» (حجم/انقضا) قابل ویرایش‌اند.
_MANUAL_RESELLER_DEFAULT_QUOTA_GB = 50
_MANUAL_RESELLER_DEFAULT_DURATION_DAYS = 30


@router.callback_query(F.data.startswith("uadm_mkres:"))
async def uadm_make_reseller_confirm(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        return
    if await db.get_reseller_by_user(user["id"]):
        await callback.answer("این کاربر از قبل نماینده است.", show_alert=True)
        return
    panels = await db.get_panels()
    if not panels:
        await callback.answer("ابتدا باید یک پنل تعریف کنید.", show_alert=True)
        return
    await callback.message.answer(
        f"❓ آیا مطمئن هستید می‌خواهید کاربر {tid} را نماینده کنید؟\n\n"
        f"پنل: {panels[0]['name']}\n"
        f"حجم اولیه: {_MANUAL_RESELLER_DEFAULT_QUOTA_GB} GB\n"
        f"مدت اعتبار: {_MANUAL_RESELLER_DEFAULT_DURATION_DAYS} روز\n"
        "(این مقادیر بعداً از صفحه‌ی نماینده قابل ویرایش‌اند)",
        reply_markup=make_reseller_confirm_inline(tid),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("uadm_mkres_yes:"))
async def uadm_make_reseller_do(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        await callback.message.delete()
        return
    if await db.get_reseller_by_user(user["id"]):
        await callback.answer("این کاربر از قبل نماینده است.", show_alert=True)
        await callback.message.delete()
        return
    panels = await db.get_panels()
    if not panels:
        await callback.answer("ابتدا باید یک پنل تعریف کنید.", show_alert=True)
        await callback.message.delete()
        return

    expires_at = int(time.time()) + _MANUAL_RESELLER_DEFAULT_DURATION_DAYS * 86400
    reseller_id = await db.create_or_renew_reseller(
        user["id"], None, panels[0]["id"], _MANUAL_RESELLER_DEFAULT_QUOTA_GB, expires_at,
    )

    await callback.message.delete()
    await callback.answer("✅ کاربر نماینده شد.")
    try:
        await callback.bot.send_message(
            tid, "🤝 حساب شما توسط ادمین به نمایندگی ارتقا یافت. برای مشاهده‌ی پنل نمایندگی از منوی ربات اقدام کنید.",
        )
    except Exception:
        pass

    reseller = await db.get_reseller(reseller_id)
    text = await _reseller_detail_text(db, reseller)
    await callback.message.answer(text, reply_markup=reseller_admin_detail_inline(reseller))


@router.callback_query(F.data.startswith("uadm_mkres_no:"))
async def uadm_make_reseller_cancel(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    await callback.message.delete()
    await callback.answer("انصراف داده شد.")


@router.callback_query(F.data.startswith("uadm_msg:"))
async def uadm_msg_start(callback: CallbackQuery, is_admin: bool, state: FSMContext):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    await state.update_data(target_tid=tid)
    await state.set_state(AdminMsgToUserForm.text)
    await callback.message.answer(
        f"✉️ متن پیام برای کاربر {tid} را ارسال کنید:", reply_markup=cancel_kb()
    )
    await callback.answer()


@router.callback_query(F.data.startswith("uadm_note:"))
async def uadm_note_start(callback: CallbackQuery, is_admin: bool, state: FSMContext):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        return
    await state.update_data(target_tid=tid)
    await state.set_state(AdminUserNoteForm.text)
    current = f"\n\nیادداشت فعلی:\n{user['admin_note']}" if user.get("admin_note") else ""
    await callback.message.answer(
        f"📝 یادداشت برای کاربر {tid} را بفرستید (این فقط برای ادمین‌ها نمایش داده می‌شود، "
        f"خود کاربر آن را نمی‌بیند). برای پاک کردن یادداشت، یک خط تیره (-) بفرستید.{current}",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminUserNoteForm.text)
@admin_only
async def uadm_note_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    data = await state.get_data()
    tid = data["target_tid"]
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await message.answer("کاربر پیدا نشد", reply_markup=admin_menu())
        await state.clear()
        return
    note = "" if (message.text or "").strip() == "-" else (message.text or "").strip()
    await db.set_user_note(user["id"], note)
    await state.clear()
    text, markup = await _render_user_card(db, tid)
    await message.answer("✅ یادداشت ذخیره شد.", reply_markup=admin_menu())
    await message.answer(text, reply_markup=markup)


@router.message(AdminMsgToUserForm.text)
@admin_only
async def uadm_msg_send(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    data = await state.get_data()
    tid = data["target_tid"]
    try:
        await message.bot.send_message(tid, f"✉️ پیام از طرف مدیریت:\n\n{message.text}")
        await message.answer("✅ پیام ارسال شد.", reply_markup=admin_menu())
    except Exception as e:
        await message.answer(f"❌ ارسال پیام ناموفق بود: {e}", reply_markup=admin_menu())
    await state.clear()


@router.callback_query(F.data.startswith("uadm_addbal:"))
async def uadm_addbal_start(callback: CallbackQuery, is_admin: bool, state: FSMContext):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    await state.update_data(target_tid=tid, mode="add")
    await state.set_state(AdminBalanceAdjustForm.amount)
    await callback.message.answer(
        f"➕ مقدار افزایش موجودی برای کاربر {tid} را به تومان وارد کنید:",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("uadm_subbal:"))
async def uadm_subbal_start(callback: CallbackQuery, is_admin: bool, state: FSMContext):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    await state.update_data(target_tid=tid, mode="sub")
    await state.set_state(AdminBalanceAdjustForm.amount)
    await callback.message.answer(
        f"➖ مقدار کاهش موجودی برای کاربر {tid} را به تومان وارد کنید:",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminBalanceAdjustForm.amount)
@admin_only
async def uadm_balance_apply(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    amount = parse_positive_int(message.text or "")
    if not amount:
        await message.answer("❌ مقدار نامعتبر. دوباره وارد کنید:")
        return
    data = await state.get_data()
    tid = data["target_tid"]
    mode = data["mode"]
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await message.answer("❌ کاربر پیدا نشد.", reply_markup=admin_menu())
        await state.clear()
        return
    delta = amount if mode == "add" else -amount
    new_bal = await db.update_user_balance(user["id"], delta)
    await state.clear()
    label = "افزایش" if mode == "add" else "کاهش"
    await message.answer(
        f"✅ موجودی {label} یافت.\nموجودی جدید: {new_bal:,} تومان", reply_markup=admin_menu()
    )
    try:
        await message.bot.send_message(
            tid, f"💰 موجودی شما {delta:+,} تومان تغییر کرد.\nموجودی جدید: {new_bal:,} تومان"
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("uadm_subs:"))
async def uadm_subs(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    user = await db.get_user_by_telegram_id(tid)
    if not user:
        await callback.answer("کاربر پیدا نشد", show_alert=True)
        return
    subs = await db.get_user_subscriptions(user["id"])
    if not subs:
        await callback.answer("این کاربر سرویسی ندارد.", show_alert=True)
        return
    await callback.message.edit_text(
        f"📦 سرویس‌های کاربر {tid}:",
        reply_markup=admin_user_services_inline(subs, tid),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("uadm_sub:"))
async def uadm_sub_detail(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    _, sub_id_s, tid_s = callback.data.split(":")
    sub_id, tid = int(sub_id_s), int(tid_s)
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = (
        f"📦 سرویس #{sub['id']}\n"
        f"📧 {sub['email']}\n"
        f"📊 {sub['volume_gb']} GB\n"
        f"📡 {sub.get('panel_name', '')}\n"
        f"وضعیت: {sub['status']}"
    )
    await callback.message.edit_text(text, reply_markup=admin_sub_actions_inline(sub_id, tid))
    await callback.answer()


@router.callback_query(F.data.startswith("admin_getconfig:"))
async def admin_get_config(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    links = load_config_links(sub)
    if not links:
        await callback.answer("❌ کانفیگی برای این سرویس ثبت نشده است.", show_alert=True)
        return
    for i, link in enumerate(links, 1):
        label = f"🔧 کانفیگ {i} از {len(links)}" if len(links) > 1 else "🔧 کانفیگ"
        await callback.message.answer(f"{label}:\n`{link}`", parse_mode="Markdown")
    await callback.answer()


@router.callback_query(F.data.startswith("admin_getsublink:"))
async def admin_get_sub_link(callback: CallbackQuery, is_admin: bool):
    if not is_admin:
        return
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    sub_link = sub.get("sub_link")
    if not sub_link:
        await callback.answer("❌ لینک ساب برای این سرویس ثبت نشده است.", show_alert=True)
        return
    await callback.message.answer(f"🔗 لینک سابسکریپشن:\n`{sub_link}`", parse_mode="Markdown")
    await callback.answer()


# --- FAQ admin ---
@router.message(F.text == t("admin_faq"))
async def admin_faq(message: Message, state: FSMContext):
    if message.from_user.id not in get_settings().admin_ids:
        return
    await message.answer(
        "❓ برای افزودن FAQ: /add_faq\n"
        "برای حذف: /del_faq [id]"
    )


@router.message(Command("add_faq"))
async def add_faq_start(message: Message, state: FSMContext):
    if message.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminFAQForm.question)
    await message.answer("سوال:", reply_markup=cancel_kb())


@router.message(AdminFAQForm.question)
@admin_only
async def add_faq_question(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    await state.update_data(question=message.text)
    await state.set_state(AdminFAQForm.answer)
    await message.answer("پاسخ:")


@router.message(AdminFAQForm.answer)
@admin_only
async def add_faq_answer(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    data = await state.get_data()
    db = get_db()
    fid = await db.add_faq(data["question"], message.text)
    await state.clear()
    await message.answer(f"✅ FAQ #{fid} اضافه شد.", reply_markup=admin_menu())


@router.message(Command("del_faq"))
async def del_faq(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("استفاده: /del_faq [id]")
        return
    db = get_db()
    await db.delete_faq(int(parts[1]))
    await message.answer("✅ حذف شد.")


# --- Broadcast ---
@router.message(F.text == t("admin_broadcast"))
async def broadcast_start(message: Message, state: FSMContext):
    if message.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminBroadcastForm.text)
    await message.answer("📢 متن پیام همگانی:", reply_markup=cancel_kb())


@router.message(AdminBroadcastForm.text)
@admin_only
async def broadcast_send(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    db = get_db()
    users = await db._fetchall("SELECT telegram_id FROM users")
    total = len(users)
    ok, fail = 0, 0
    progress_msg = await message.answer(f"⏳ در حال ارسال... 0 / {total}")
    for i, u in enumerate(users, start=1):
        for attempt in range(3):
            try:
                await message.bot.send_message(u["telegram_id"], message.text)
                ok += 1
                break
            except TelegramRetryAfter as e:
                # Telegram itself is telling us to slow down — this is not a
                # failure, just back off exactly as long as it asked and
                # retry the SAME user, so they still receive the broadcast.
                await asyncio.sleep(e.retry_after)
                continue
            except Exception:
                fail += 1
                break
        else:
            fail += 1
        # A small pause between sends keeps us safely under Telegram's
        # ~30 messages/second global flood limit, so most users never
        # trigger TelegramRetryAfter in the first place.
        await asyncio.sleep(0.05)
        if i % 25 == 0 or i == total:
            try:
                await progress_msg.edit_text(f"⏳ در حال ارسال... {i} / {total}")
            except Exception:
                pass
    await state.clear()
    await message.answer(f"✅ ارسال شد: {ok} | ❌ ناموفق: {fail}", reply_markup=admin_menu())


# --- Referral Broadcast ---
DEFAULT_REFERRAL_BROADCAST_TEXT = (
    "سلام خوبی؟\n"
    "من یه مدته از اینجا فیلترشکن میگیرم خیلی راضیم \n"
    "تو هم اگه خواستی میتونی از این ربات کانفیگ بگیری.\n\n"
    "برای خرید فیلترشکن با ۲۰ درصد تخفیف بزن رو لینک زیر! 🎉\n"
    "👉 {link}"
)


@router.message(F.text == t("admin_referral_broadcast"))
@admin_only
async def referral_broadcast_start(message: Message):
    db = get_db()
    if await db.get_setting("referral_enabled", "0") != "1":
        await message.answer("⚠️ سیستم معرفی (رفرال) در حال حاضر در تنظیمات غیرفعال است.")
        return

    me = await message.bot.get_me()
    bot_username = me.username or ""

    reward_type = await db.get_setting("referral_reward_type", "percent")
    reward_value_raw = await db.get_setting("referral_reward_value", "0")
    try:
        reward_value_num = float(reward_value_raw or "0")
    except ValueError:
        reward_value_num = 0

    if reward_type == "fixed":
        reward_desc = f"{int(reward_value_num):,} تومان"
    else:
        reward_desc = f"{reward_value_num:g}٪"

    promo_template = await db.get_setting("referral_broadcast_text", DEFAULT_REFERRAL_BROADCAST_TEXT)
    sample_link = f"https://t.me/{bot_username}?start=ref_SAMPLE"
    if "{link}" in promo_template:
        sample_promo = promo_template.replace("{link}", sample_link)
    else:
        sample_promo = f"{promo_template}\n\n👉 {sample_link}"

    sample_reply = (
        "پیام بالا حاوی لینک زیرمجموعه گیری شماست\n"
        f"با ارسال این پیام به دوستانتون و ورود اونها در ربات، {reward_desc} از مبلغ خریدشون به کیف پول شما اضافه میشه 💰\n\n"
        f"🔗 لینک شما:\n{sample_link}\n"
        "🫂 زیرمجموعه های شما: 0\n"
        "💰 درآمد شما: 0 تومان"
    )

    users_count_row = await db._fetchone("SELECT COUNT(*) as c FROM users")
    total_users = users_count_row["c"] if users_count_row else 0

    preview_text = (
        "📣 **ارسال همگانی لینک رفرال اختصاصی برای تمام کاربران**\n\n"
        f"👥 تعداد کل کاربران: **{total_users} نفر**\n\n"
        "▫️ **پیش‌نمایش پیام اول (تبلیغاتی):**\n"
        "────────────────────\n"
        f"{sample_promo}\n"
        "────────────────────\n\n"
        "▫️ **پیش‌نمایش پیام دوم (ریپلای روی پیام بالا با اطلاعات زیرمجموعه):**\n"
        "────────────────────\n"
        f"{sample_reply}\n"
        "────────────────────\n\n"
        "⚠️ آیا از شروع ارسال همگانی رفرال برای تمامی کاربران اطمینان دارید؟"
    )

    await message.answer(preview_text, reply_markup=referral_broadcast_confirm_inline())


@router.callback_query(F.data == "ref_bcast:cancel")
@admin_only
async def referral_broadcast_cancel(callback: CallbackQuery):
    await callback.message.edit_text(t("operation_cancelled"))
    await callback.answer()


@router.callback_query(F.data == "ref_bcast:confirm")
@admin_only
async def referral_broadcast_confirm(callback: CallbackQuery):
    await callback.answer("🚀 ارسال همگانی رفرال آغاز شد...", show_alert=False)
    db = get_db()
    users = await db._fetchall("SELECT id, telegram_id FROM users")
    total = len(users)

    me = await callback.bot.get_me()
    bot_username = me.username or ""

    reward_type = await db.get_setting("referral_reward_type", "percent")
    reward_value_raw = await db.get_setting("referral_reward_value", "0")
    try:
        reward_value_num = float(reward_value_raw or "0")
    except ValueError:
        reward_value_num = 0

    if reward_type == "fixed":
        reward_desc = f"{int(reward_value_num):,} تومان"
    else:
        reward_desc = f"{reward_value_num:g}٪"

    promo_template = await db.get_setting("referral_broadcast_text", DEFAULT_REFERRAL_BROADCAST_TEXT)

    ok, fail, blocked = 0, 0, 0
    progress_msg = await callback.message.edit_text(f"⏳ در حال ارسال لینک‌های رفرال... 0 / {total}")

    for i, u in enumerate(users, start=1):
        try:
            ref_code = await db.get_or_create_referral_code(u["id"])
            link = f"https://t.me/{bot_username}?start=ref_{ref_code}"
            stats = await db.get_referral_stats(u["id"])

            if "{link}" in promo_template:
                promo_text = promo_template.replace("{link}", link)
            else:
                promo_text = f"{promo_template}\n\n👉 {link}"

            reply_text = (
                "پیام بالا حاوی لینک زیرمجموعه گیری شماست\n"
                f"با ارسال این پیام به دوستانتون و ورود اونها در ربات، {reward_desc} از مبلغ خریدشون به کیف پول شما اضافه میشه 💰\n\n"
                f"🔗 لینک شما:\n{link}\n"
                f"🫂 زیرمجموعه های شما: {stats['referred_count']}\n"
                f"💰 درآمد شما: {stats['total_earned']:,} تومان"
            )

            sent = False
            for attempt in range(3):
                try:
                    msg1 = await callback.bot.send_message(u["telegram_id"], promo_text)
                    await callback.bot.send_message(
                        u["telegram_id"],
                        reply_text,
                        reply_to_message_id=msg1.message_id,
                    )
                    ok += 1
                    sent = True
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after)
                    continue
                except TelegramForbiddenError:
                    blocked += 1
                    sent = True
                    break
                except Exception as e:
                    err_str = str(e).lower()
                    if "blocked" in err_str or "deactivated" in err_str or "chat not found" in err_str:
                        blocked += 1
                    else:
                        fail += 1
                    sent = True
                    break
            if not sent:
                fail += 1
        except Exception:
            fail += 1

        await asyncio.sleep(0.05)
        if i % 25 == 0 or i == total:
            try:
                await progress_msg.edit_text(
                    f"⏳ در حال ارسال لینک رفرال... {i} / {total}\n"
                    f"✅ موفق: {ok} | 🚫 بلاک/غیرفعال: {blocked} | ❌ خطا: {fail}"
                )
            except Exception:
                pass

    final_report = (
        "📣 **گزارش نهایی ارسال همگانی لینک رفرال**\n\n"
        f"👥 کل کاربران: {total} نفر\n"
        f"✅ ارسال موفق: {ok} نفر\n"
        f"🚫 بلاک کرده / غیرفعال: {blocked} نفر\n"
        f"❌ ناموفق / خطای دیگر: {fail} نفر"
    )
    try:
        await progress_msg.edit_text(final_report)
    except Exception:
        await callback.message.answer(final_report)


# ─── Settings ────────────────────────────────────────────────────────────────

# دکمه‌های آماده برای کلیدهای دوحالته (روشن/خاموش)
_BOOL_CHOICES = [("1", "✅ فعال کردن"), ("0", "❌ غیرفعال کردن")]
# دکمه‌های آماده برای نوع پاداش رفرال
_REFERRAL_TYPE_CHOICES = [("percent", "📊 درصدی از مبلغ خرید"), ("fixed", "💰 مبلغ ثابت تومانی")]
# دکمه‌های انتخاب روش پرداخت
_PAYMENT_MODE_CHOICES = [
    ("both", "🔄 هر دو روش (انتخاب با کاربر)"),
    ("cardgozar", "🚀 فقط درگاه کارت‌گذر (خودکار)"),
    ("card", "💳 فقط کارت به کارت دستی (فیش)"),
    ("none", "⛔ غیرفعال‌سازی موقت تمامی روش‌ها"),
]

# تعریف مشخصات هر کلید تنظیمات.
# type: "text" (پیش‌فرض) = با تایپ مقدار جدید تغییر می‌کند.
#       "bool" / "choice" = با دکمه‌ی شیشه‌ای و بدون تایپ عوض می‌شود؛ زدن
#       دکمه‌ی مربوطه همون لحظه ذخیره می‌شه و توی همون پیام (بدون باز شدن
#       منوی جدید) وضعیت به‌روز نشون داده می‌شه.
_SETTINGS_META = {
    "payment_method_mode": {
        "label": "💳 روش پرداخت فعال",
        "hint": "تعیین روش پرداخت کاربران: هر دو روش با انتخاب کاربر، فقط درگاه آنلاین کارت‌گذر، فقط کارت‌به‌کارت دستی (رسید)، یا غیرفعال‌سازی کامل.",
        "type": "choice",
        "choices": _PAYMENT_MODE_CHOICES,
    },
    "cardgozar_enabled": {
        "label": "🚀 وضعیت درگاه کارت‌گذر",
        "hint": "فعال یا غیرفعال بودن درگاه پرداخت هوشمند کارت‌گذر.",
        "type": "bool",
        "choices": _BOOL_CHOICES,
    },
    "card_payment_enabled": {
        "label": "📸 وضعیت کارت به کارت دستی (ارسال فیش)",
        "hint": "فعال یا غیرفعال بودن روش پرداخت کارت به کارت دستی و ارسال فیش.",
        "type": "bool",
        "choices": _BOOL_CHOICES,
    },
    "card_number": {
        "label": "💳 شماره کارت بانکی",
        "hint": "شماره کارت ۱۶ رقمی بانکی برای کارت به کارت دستی کاربران. مثال: 6037991234567890",
    },
    "card_holder": {
        "label": "👤 نام صاحب حساب کارت",
        "hint": "نام و نام خانوادگی صاحب حساب کارت بانکی. مثال: علی محمدی",
    },
    "cardgozar_api_key": {
        "label": "🔑 کلید API کارت‌گذر",
        "hint": "کلید API دریافتی از پنل کارت‌گذر (cardgozar.ir/dashboard/api-keys/).",
    },
    "cardgozar_secret_key": {
        "label": "🔐 کلید Secret کارت‌گذر",
        "hint": "اختیاری — در نسخه جدید API کارت‌گذر، امضای وب‌هوک با همان کلید API (cg_live_...) انجام می‌شود. برای پاک‌کردن - بفرستید.",
    },
    "cardgozar_callback_url": {
        "label": "🌐 آدرس Callback کارت‌گذر",
        "hint": "آدرس عمومی (ترجیحاً https:// و بدون آی‌پی خصوصی/لوکال و با اسلش پایانی /) برای بازگشت خریدار و وب‌هوک.\nدر صورت خالی بودن، خودکار از PANEL_URL ساخته می‌شود و اگر توسط ضد-SSRF کارت‌گذر رد شود، ربات به‌صورت خودکار با استعلام دوره‌ای پرداخت را تایید می‌کند. برای پاک‌کردن - بفرستید.",
    },
    "welcome_text":       {"label": "👋 متن خوش‌آمد",            "hint": "متن پیامی که کاربران تازه‌وارد دریافت می‌کنند."},
    "support_text":       {"label": "🆘 متن پشتیبانی",           "hint": "متن نمایش‌داده‌شده در بخش پشتیبانی."},
    "support_username":   {"label": "📱 یوزرنیم پشتیبان",        "hint": "یوزرنیم ادمین پشتیبانی (بدون @). مثال: MorsVpnAdmin"},
    "trial_enabled":      {"label": "🎁 اکانت تست", "hint": "فعال یا غیرفعال بودن اکانت تست.", "type": "bool", "choices": _BOOL_CHOICES},
    "trial_product_id":   {"label": "📦 ID محصول تست",            "hint": "آیدی عددی محصولی که برای اکانت تست استفاده می‌شود."},
    "trial_panel_id":     {"label": "🖥 ID پنل تست",              "hint": "آیدی عددی پنلی که اکانت تست روی آن ساخته می‌شود."},
    "trial_volume_gb":    {"label": "📊 حجم تست (GB)",            "hint": "حجم اکانت تست به گیگابایت. مثال: 0.1"},
    "trial_duration_days":{"label": "⏱ مدت تست (روز)",           "hint": "تعداد روزهای اکانت تست. مثال: 1"},
    "trial_extra_message": {"label": "📝 توضیحات بعد از اکانت تست", "hint": "متنی که بلافاصله بعد از پیام دریافت اکانت تست، به‌صورت یک پیام جداگانه برای کاربر ارسال می‌شود. برای غیرفعال‌کردن، علامت - را بفرستید."},
    "channel_required":   {"label": "🔒 کانال اجباری (ID)",       "hint": "آیدی عددی یا یوزرنیم کانال. مثال: -1001234567890 یا @channel\nبرای غیرفعال‌کردن - بفرستید."},
    "channel_invite_link":{"label": "🔗 لینک دعوت کانال",         "hint": "لینک دعوت کانال که به کاربران نمایش داده می‌شود.\nمثال: https://t.me/morsVPN"},
    "min_deposit":        {"label": "💰 حداقل شارژ (تومان)",      "hint": "کمترین مبلغ قابل شارژ کیف پول به تومان. مثال: 10000"},
    "auto_payment_enabled": {"label": "🤖 تایید خودکار پرداخت (پیامک بانکی)", "hint": "فعال = تشخیص خودکار از روی پیامک بانک. غیرفعال = روش قبلی: ارسال رسید و تأیید دستی ادمین.", "type": "bool", "choices": _BOOL_CHOICES},
    "auto_payment_secret":  {"label": "🔑 کلید امنیتی وبهوک پیامک", "hint": "این مقدار باید دقیقاً همون چیزی باشه که در هدر X-Webhook-Secret برنامه‌ی فورواردر پیامک تنظیم می‌کنید. برای امنیت، یک رشته‌ی تصادفی و طولانی انتخاب کنید."},
    "auto_payment_port":    {"label": "🔌 پورت وبهوک پرداخت خودکار", "hint": "پورتی که سرویس مستقل وبهوک پیامک بانکی روی آن گوش می‌دهد — کاملاً جدا از پورت پنل وب مینی‌اپ. بعد از تغییر، این سرویس خودکار ری‌استارت می‌شود تا پورت جدید اعمال شود. مطمئن شوید این پورت در فایروال سرور باز است."},
    "support_contact_enabled": {"label": "📞 نمایش آیدی پشتیبانی", "hint": "فعال = متن/آیدی پشتیبانی بالای بخش پشتیبانی نمایش داده می‌شود. غیرفعال = فقط گزینه‌ی تیکت نمایش داده می‌شود.", "type": "bool", "choices": _BOOL_CHOICES},
    "expiry_reminder_enabled": {"label": "⏰ یادآور انقضا", "hint": "با فعال بودن، کاربران و نمایندگان قبل از انقضای سرویس/نمایندگی‌شان پیام یادآوری دریافت می‌کنند.", "type": "bool", "choices": _BOOL_CHOICES},
    "expiry_reminder_days_before": {"label": "⏰ فاصله یادآور انقضا (روز)", "hint": "چند روز قبل از انقضا به کاربر/نماینده پیام یادآوری فرستاده شود. مثال: 3"},
    "referral_enabled": {"label": "🤝 سیستم معرفی", "hint": "فعال یا غیرفعال بودن سیستم معرفی (رفرال).", "type": "bool", "choices": _BOOL_CHOICES},
    "referral_reward_type": {
        "label": "🤝 نوع پاداش معرفی",
        "hint": "پاداشی که به ازای هر خرید موفق کاربر معرفی‌شده به کیف پول معرف واریز می‌شود، یا درصدی از مبلغ همون خرید است یا یک مبلغ ثابت.",
        "type": "choice", "choices": _REFERRAL_TYPE_CHOICES,
    },
    "referral_reward_value": {
        "label": "🤝 مقدار پاداش معرفی",
        "hint": "اگر نوع پاداش «درصدی» است: عددی بین 1 تا 100 وارد کنید (درصدی از مبلغ هر خرید کاربر معرفی‌شده). اگر «مبلغ ثابت» است: مبلغی به تومان وارد کنید که به ازای هر خرید کاربر معرفی‌شده به کیف پول معرف واریز می‌شود. 0 = بدون پاداش.",
    },
    "referral_broadcast_text": {
        "label": "📣 متن تبلیغاتی ارسال همگانی رفرال",
        "hint": "متن پیام تبلیغاتی که در ارسال همگانی رفرال برای کاربران فرستاده می‌شود. از {link} در متن برای درج خودکار لینک اختصاصی هر کاربر استفاده کنید.",
    },
    "backup_schedule_enabled": {"label": "🗄 بکاپ خودکار زمان‌بندی‌شده", "hint": "با فعال بودن، فقط دیتابیس ربات به‌صورت خودکار بکاپ گرفته و به‌صورت بی‌صدا (بدون نوتیفیکیشن) برای همه‌ی ادمین‌ها در تلگرام ارسال می‌شود.", "type": "bool", "choices": _BOOL_CHOICES},
    "backup_schedule_interval_hours": {"label": "🗄 فاصله بکاپ خودکار (ساعت)", "hint": "هر چند ساعت یک‌بار بکاپ خودکار گرفته شود. مثال: 24 (هر روز یک‌بار)"},
    "backup_schedule_retention_count": {"label": "🗄 تعداد بکاپ‌های نگه‌داشته‌شده", "hint": "چند بکاپ خودکار اخیر روی سرور نگه‌داشته شود؛ بکاپ‌های خودکار قدیمی‌تر خودکار پاک می‌شوند. مثال: 14"},
}

_SETTINGS_KEYS = list(_SETTINGS_META.keys())


def _setting_display_value(key: str, value: str) -> str:
    """مقدار خام یک تنظیم رو برای نمایش انسانی برمی‌گردونه (مثلاً '1' -> '✅ فعال')."""
    meta = _SETTINGS_META.get(key, {})
    choices = meta.get("choices")
    if choices:
        for v, label in choices:
            if v == value:
                # ایموجی ابتدای برچسب دکمه رو هم برای نمایش خلاصه نگه می‌داریم
                return label
    return value


def settings_main_inline() -> InlineKeyboardMarkup:
    """منوی اصلی تنظیمات — یک دکمه به ازای هر کلید."""
    rows = [
        [InlineKeyboardButton(text="💳 مدیریت روش‌های پرداخت و درگاه کارت‌گذر", callback_data="cfg_pg_menu")]
    ]
    for key, meta in _SETTINGS_META.items():
        rows.append([InlineKeyboardButton(text=meta["label"], callback_data=f"cfg_edit:{key}")])
    rows.append([InlineKeyboardButton(text="📲 مدیریت نرم‌افزارهای دانلود (تست)", callback_data="adm_app_list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _settings_overview_text(db) -> str:
    lines = ["⚙️ تنظیمات ربات\n"]
    for key, meta in _SETTINGS_META.items():
        v = await db.get_setting(key, "")
        if meta.get("type") in ("bool", "choice"):
            v_safe = html.escape(_setting_display_value(key, v)) if v else "—"
        else:
            v_safe = html.escape(v[:60]) + ("…" if len(v) > 60 else "")
            v_safe = v_safe or "—"
        lines.append(f"{meta['label']}:\n  <code>{v_safe}</code>\n")
    lines.append("\nبرای تغییر هر مورد روی دکمه مربوطه بزنید 👇")
    return "\n".join(lines)


def _toggle_setting_inline(key: str, current: str) -> InlineKeyboardMarkup:
    """کیبورد شیشه‌ای دکمه‌های یک تنظیم دوحالته/چندگزینه‌ای؛ گزینه‌ی فعلی
    با ✅ مشخص می‌شه، همه‌ی گزینه‌ها همیشه قابل انتخاب باقی می‌مونن تا
    ادمین بتونه هر لحظه دوباره تغییرش بده."""
    meta = _SETTINGS_META[key]
    rows = []
    for v, label in meta["choices"]:
        prefix = "✅ " if v == current else "▫️ "
        rows.append([InlineKeyboardButton(text=f"{prefix}{label}", callback_data=f"cfg_set:{key}:{v}")])
    rows.append([InlineKeyboardButton(text="🔙 بازگشت به تنظیمات", callback_data="cfg_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _toggle_setting_text(db, key: str, current: str) -> str:
    meta = _SETTINGS_META[key]
    cur_label = _setting_display_value(key, current) if current else "—"
    return (
        f"{meta['label']}\n\n"
        f"📌 وضعیت فعلی: <b>{html.escape(cur_label)}</b>\n\n"
        f"💡 {meta['hint']}\n\n"
        "برای تغییر، یکی از دکمه‌های زیر را بزنید 👇"
    )


@router.message(F.text == t("admin_settings"))
async def admin_settings(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    text = await _settings_overview_text(db)
    await message.answer(text, reply_markup=settings_main_inline(), parse_mode="HTML")


@router.callback_query(F.data == "cfg_back")
@admin_only
async def cfg_back(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = get_db()
    text = await _settings_overview_text(db)
    await callback.message.edit_text(text, reply_markup=settings_main_inline(), parse_mode="HTML")
    await callback.answer()


async def _payment_gateways_overview_text(db) -> str:
    mode = await db.get_setting("payment_method_mode", "both")
    cg_enabled = (await db.get_setting("cardgozar_enabled", "1")) == "1"
    card_enabled = (await db.get_setting("card_payment_enabled", "1")) == "1"
    api_key = await db.get_setting("cardgozar_api_key", "")
    secret_key = await db.get_setting("cardgozar_secret_key", "")
    callback_url = await db.get_setting("cardgozar_callback_url", "")
    settings = get_settings()
    card_number = (settings.card_number or "").strip() or (await db.get_setting("card_number", "")).strip()
    card_holder = (settings.card_holder or "").strip() or (await db.get_setting("card_holder", "")).strip()

    mode_names = {
        "both": "🔄 هر دو روش (انتخاب با مشتری)",
        "cardgozar": "🚀 فقط درگاه پرداخت کارت‌گذر (تایید خودکار)",
        "card": "💳 فقط کارت به کارت دستی (ارسال فیش)",
        "none": "⛔ تمامی روش‌های پرداخت غیرفعال هستند",
    }

    panel_url = (get_settings().panel_url or "").rstrip("/")
    default_callback = f"{panel_url}/api/payments/cardgozar/callback/" if panel_url else "— (نیاز به تنظیم PANEL_URL)"
    effective_callback = callback_url or default_callback
    callback_note = ""
    if effective_callback.startswith("http") and sanitize_callback_url(effective_callback) is None:
        callback_note = " (⚠️ محلی/خصوصی — تایید از طریق استعلام خودکار)"

    lines = [
        "💳 <b>مدیریت درگاه‌های پرداخت و روش‌های تسویه</b>\n",
        f"⚙️ <b>روش پرداخت فعال:</b> {mode_names.get(mode, mode)}\n",
        "────────────────────",
        "🚀 <b>تنظیمات درگاه خودکار کارت‌گذر (CardGozar):</b>",
        f"• وضعیت درگاه: {'🟢 فعال' if cg_enabled else '🔴 غیرفعال'}",
        f"• کلید API: <code>{api_key[:10] + '...' if len(api_key) > 10 else (api_key or '❌ تنظیم نشده')}</code>",
        f"• کلید Secret: <code>{secret_key[:10] + '...' if len(secret_key) > 10 else (secret_key or '❌ تنظیم نشده')}</code>",
        f"• آدرس وبهوک / بازگشت: <code>{html.escape(effective_callback)}</code>{callback_note}\n",
        "────────────────────",
        "💳 <b>تنظیمات کارت‌به‌کارت دستی (ارسال رسید):</b>",
        f"• وضعیت روش کارت‌به‌کارت: {'🟢 فعال' if card_enabled else '🔴 غیرفعال'}",
        f"• شماره کارت: <code>{card_number or '❌ تنظیم نشده'}</code>",
        f"• صاحب حساب: <b>{card_holder or '—'}</b>\n",
        "جهت تغییر هر مورد، فعال/غیرفعال‌سازی سریع یا تست اتصال، از دکمه‌های زیر استفاده کنید 👇"
    ]
    return "\n".join(lines)


@router.callback_query(F.data == "cfg_pg_menu")
@admin_only
async def cfg_pg_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = get_db()
    text = await _payment_gateways_overview_text(db)
    mode = await db.get_setting("payment_method_mode", "both")
    cg_enabled = (await db.get_setting("cardgozar_enabled", "1")) == "1"
    card_enabled = (await db.get_setting("card_payment_enabled", "1")) == "1"
    api_key = await db.get_setting("cardgozar_api_key", "")
    secret_key = await db.get_setting("cardgozar_secret_key", "")
    settings = get_settings()
    card_num = (settings.card_number or "").strip() or (await db.get_setting("card_number", "")).strip()

    markup = admin_payment_gateways_inline(
        current_mode=mode,
        cg_enabled=cg_enabled,
        card_enabled=card_enabled,
        has_api_key=bool(api_key.strip()),
        has_secret=bool(secret_key.strip()),
        has_card_number=bool(card_num),
    )
    await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "cfg_pg_switch_mode")
@admin_only
async def cfg_pg_switch_mode(callback: CallbackQuery):
    db = get_db()
    mode = await db.get_setting("payment_method_mode", "both")
    text = (
        "⚙️ <b>انتخاب روش پرداخت فعال در ربات</b>\n\n"
        "لطفاً مشخص کنید کاربران هنگام واریز یا خرید، از چه روشی پرداخت کنند:\n\n"
        "• <b>🔄 هر دو روش (انتخاب کاربر):</b> هنگام پرداخت گزینه‌ها به کاربر نمایش داده شده و خریدار روش دلخواهش را انتخاب می‌کند.\n"
        "• <b>🚀 فقط درگاه کارت‌گذر:</b> کاربر مستقیماً به درگاه هدایت می‌شود و سفارش آنی تحویل داده می‌شود.\n"
        "• <b>💳 فقط کارت‌به‌کارت دستی:</b> کاربر شماره کارت را می‌بیند و تصویر فیش را برای تایید ادمین می‌فرستد.\n"
        "• <b>⛔ غیرفعال‌سازی کامل:</b> تمامی تراکنش‌ها و پرداخت‌ها موقتاً مسدود می‌شوند."
    )
    await callback.message.edit_text(text, reply_markup=admin_payment_mode_switch_inline(mode), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("cfg_pg_set_mode:"))
@admin_only
async def cfg_pg_set_mode(callback: CallbackQuery, state: FSMContext):
    new_mode = callback.data.split(":", 1)[1]
    db = get_db()
    await db.set_setting("payment_method_mode", new_mode)
    if new_mode == "both":
        await db.set_setting("cardgozar_enabled", "1")
        await db.set_setting("card_payment_enabled", "1")
    elif new_mode == "cardgozar":
        await db.set_setting("cardgozar_enabled", "1")
        await db.set_setting("card_payment_enabled", "0")
    elif new_mode == "card":
        await db.set_setting("cardgozar_enabled", "0")
        await db.set_setting("card_payment_enabled", "1")
    elif new_mode == "none":
        await db.set_setting("cardgozar_enabled", "0")
        await db.set_setting("card_payment_enabled", "0")
    await callback.answer("✅ روش پرداخت به‌روز شد.")
    await cfg_pg_menu(callback, state)


@router.callback_query(F.data == "cfg_pg_toggle_cg")
@admin_only
async def cfg_pg_toggle_cg(callback: CallbackQuery, state: FSMContext):
    db = get_db()
    current = await db.get_setting("cardgozar_enabled", "1")
    new_val = "0" if current == "1" else "1"
    await db.set_setting("cardgozar_enabled", new_val)
    card_on = (await db.get_setting("card_payment_enabled", "1")) == "1"
    if new_val == "1" and card_on:
        await db.set_setting("payment_method_mode", "both")
    elif new_val == "1":
        await db.set_setting("payment_method_mode", "cardgozar")
    elif card_on:
        await db.set_setting("payment_method_mode", "card")
    else:
        await db.set_setting("payment_method_mode", "none")
    status_str = "فعال" if new_val == "1" else "غیرفعال"
    await callback.answer(f"✅ درگاه کارت‌گذر {status_str} شد.")
    await cfg_pg_menu(callback, state)


@router.callback_query(F.data == "cfg_pg_toggle_card")
@admin_only
async def cfg_pg_toggle_card(callback: CallbackQuery, state: FSMContext):
    db = get_db()
    current = await db.get_setting("card_payment_enabled", "1")
    new_val = "0" if current == "1" else "1"
    await db.set_setting("card_payment_enabled", new_val)
    cg_on = (await db.get_setting("cardgozar_enabled", "1")) == "1"
    if new_val == "1" and cg_on:
        await db.set_setting("payment_method_mode", "both")
    elif new_val == "1":
        await db.set_setting("payment_method_mode", "card")
    elif cg_on:
        await db.set_setting("payment_method_mode", "cardgozar")
    else:
        await db.set_setting("payment_method_mode", "none")
    status_str = "فعال" if new_val == "1" else "غیرفعال"
    await callback.answer(f"✅ کارت به کارت دستی (ارسال فیش) {status_str} شد.")
    await cfg_pg_menu(callback, state)


@router.callback_query(F.data == "cfg_pg_test_cg")
@admin_only
async def cfg_pg_test_cg(callback: CallbackQuery):
    db = get_db()
    api_key = await db.get_setting("cardgozar_api_key", "")
    secret_key = await db.get_setting("cardgozar_secret_key", "")

    if not api_key:
        await callback.answer("❌ ابتدا کلید API کارت‌گذر را وارد کنید.", show_alert=True)
        return

    await callback.answer("⏳ در حال ارزیابی ارتباط با درگاه کارت‌گذر...")
    client = CardGozarClient(api_key=api_key, secret_key=secret_key)
    ok, msg = await client.test_connection()
    if ok:
        await callback.message.answer(f"✅ <b>تست درگاه کارت‌گذر موفقیت‌آمیز بود!</b>\n\n{msg}", parse_mode="HTML")
    else:
        await callback.message.answer(f"❌ <b>خطا در تست درگاه کارت‌گذر:</b>\n\n{msg}", parse_mode="HTML")


@router.callback_query(F.data == "cfg_pg_card_info")
@admin_only
async def cfg_pg_card_info(callback: CallbackQuery):
    rows = [
        [InlineKeyboardButton(text="🔢 ویرایش شماره کارت", callback_data="cfg_edit:card_number")],
        [InlineKeyboardButton(text="👤 ویرایش نام صاحب حساب", callback_data="cfg_edit:card_holder")],
        [InlineKeyboardButton(text="🔙 بازگشت به مدیریت درگاه‌ها", callback_data="cfg_pg_menu")],
    ]
    await callback.message.edit_text(
        "💳 <b>تنظیم شماره کارت و نام صاحب حساب (کارت‌به‌کارت دستی)</b>\n\nیکی از گزینه‌های زیر را انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("cfg_edit:"))
async def cfg_edit_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    key = callback.data.split(":", 1)[1]
    if key not in _SETTINGS_META:
        await callback.answer("کلید نامعتبر", show_alert=True)
        return
    meta = _SETTINGS_META[key]

    # کانال اجباری — فلو دو مرحله‌ای مخصوص خودش را دارد
    if key == "channel_required":
        await state.set_state(AdminChannelForm.channel_id)
        await callback.message.answer(
            "🔒 آیدی یا یوزرنیم کانال را برای بررسی عضویت ارسال کنید.\n"
            "مثال: @your_channel یا -1001234567890 (آیدی عددی برای کانال خصوصی)\n\n"
            "⚠️ ربات باید ادمین همان کانال باشد.\n"
            "برای غیرفعال‌کردن عضویت اجباری، علامت - را بفرستید.",
            reply_markup=cancel_kb(),
        )
        await callback.answer()
        return

    # کلیدهای دوحالته/چندگزینه‌ای (روشن/خاموش، نوع پاداش و ...) — با دکمه‌ی
    # شیشه‌ای و بدون تایپ عوض می‌شن؛ منوی اضافه‌ای هم باز نمی‌شه، همین پیام
    # تنظیمات ویرایش می‌شه و وارد زیرمنوی همون کلید می‌شه.
    if meta.get("type") in ("bool", "choice"):
        await state.clear()
        db = get_db()
        cur = await db.get_setting(key, meta["choices"][-1][0])
        text = await _toggle_setting_text(db, key, cur)
        await callback.message.edit_text(text, reply_markup=_toggle_setting_inline(key, cur), parse_mode="HTML")
        await callback.answer()
        return

    # لینک دعوت کانال — فلو تک‌مرحله‌ای
    if key == "channel_invite_link":
        await state.update_data(settings_key=key)
        await state.set_state(AdminSettingsForm.value)
        db = get_db()
        cur = await db.get_setting(key, "")
        await callback.message.answer(
            f"{_SETTINGS_META[key]['label']}\n\n"
            f"📌 مقدار فعلی: <code>{html.escape(cur) or '—'}</code>\n\n"
            f"💡 {_SETTINGS_META[key]['hint']}\n\n"
            "مقدار جدید را ارسال کنید:",
            reply_markup=cancel_kb(),
            parse_mode="HTML",
        )
        await callback.answer()
        return

    # بقیه کلیدها — تک‌مرحله‌ای عمومی
    await state.update_data(settings_key=key)
    await state.set_state(AdminSettingsForm.value)
    db = get_db()
    cur = await db.get_setting(key, "")
    await callback.message.answer(
        f"{_SETTINGS_META[key]['label']}\n\n"
        f"📌 مقدار فعلی: <code>{html.escape(cur) or '—'}</code>\n\n"
        f"💡 {_SETTINGS_META[key]['hint']}\n\n"
        "مقدار جدید را ارسال کنید:",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("cfg_set:"))
async def cfg_set_value(callback: CallbackQuery, state: FSMContext):
    """ذخیره‌ی مقدار یک تنظیم دوحالته/چندگزینه‌ای با زدن دکمه‌ی شیشه‌ای —
    بدون تایپ و بدون باز شدن پیام/منوی جدید؛ همون پیام آپدیت می‌شه."""
    if callback.from_user.id not in get_settings().admin_ids:
        return
    try:
        _, key, value = callback.data.split(":", 2)
    except ValueError:
        await callback.answer("داده نامعتبر", show_alert=True)
        return
    meta = _SETTINGS_META.get(key)
    if not meta or meta.get("type") not in ("bool", "choice"):
        await callback.answer("کلید نامعتبر", show_alert=True)
        return
    valid_values = {v for v, _ in meta["choices"]}
    if value not in valid_values:
        await callback.answer("مقدار نامعتبر", show_alert=True)
        return

    db = get_db()

    # فعال‌سازی تایید خودکار پرداخت بدون کلید امنیتی از قبل تنظیم‌شده مجاز نیست
    if key == "auto_payment_enabled" and value == "1" and not (await db.get_setting("auto_payment_secret", "")):
        await callback.answer(
            "❌ قبل از فعال‌کردن تایید خودکار، باید «کلید امنیتی وبهوک پیامک» را از همین منو تنظیم کنید.",
            show_alert=True,
        )
        return

    await db.set_setting(key, value)
    text = await _toggle_setting_text(db, key, value)
    await callback.message.edit_text(text, reply_markup=_toggle_setting_inline(key, value), parse_mode="HTML")
    await callback.answer("✅ ذخیره شد.")


@router.message(AdminSettingsForm.value)
@admin_only
async def cfg_save_value(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    data = await state.get_data()
    key = data.get("settings_key")
    if not key:
        await state.clear()
        return

    value = (message.text or "").strip()
    db = get_db()

    # اعتبارسنجی‌های اختصاصی
    if key == "card_number":
        clean_num = value.replace(" ", "").replace("-", "")
        trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        clean_num = clean_num.translate(trans)
        if clean_num and (not clean_num.isdigit() or len(clean_num) != 16):
            await message.answer("❌ شماره کارت بانکی باید دقیقاً ۱۶ رقم عددی باشد. لطفاً مجدداً ارسال کنید:")
            return
        value = clean_num
    if key == "auto_payment_secret" and value and len(value) < 12:
        await message.answer("❌ برای امنیت، کلید باید حداقل ۱۲ کاراکتر باشد.")
        return
    if key == "auto_payment_port":
        if not value.isdigit() or not (1 <= int(value) <= 65535):
            await message.answer("❌ باید یک شماره پورت معتبر بین 1 تا 65535 باشد.")
            return
        current_port = await db.get_setting("auto_payment_port", "8100")
        if value == current_port:
            await message.answer("ℹ️ این همان پورت فعلی است — تغییری اعمال نشد.")
            return
    if key in ("trial_product_id", "trial_panel_id", "min_deposit"):
        if not value.isdigit() or int(value) <= 0:
            await message.answer("❌ باید یک عدد صحیح مثبت باشد.")
            return
    if key in ("trial_volume_gb", "trial_duration_days"):
        try:
            assert float(value) > 0
        except (ValueError, AssertionError):
            await message.answer("❌ باید یک عدد مثبت باشد.")
            return
    if key == "referral_reward_value":
        try:
            fval = float(value)
            assert fval >= 0
        except (ValueError, AssertionError):
            await message.answer("❌ باید یک عدد غیرمنفی باشد.")
            return
        reward_type = await db.get_setting("referral_reward_type", "percent")
        if reward_type == "percent" and fval > 100:
            await message.answer("❌ درصد نمی‌تواند بیشتر از 100 باشد.")
            return
    if key == "channel_invite_link":
        if value == "-":
            value = ""
        elif not (value.startswith("http://") or value.startswith("https://")):
            await message.answer("❌ لینک باید با http:// یا https:// شروع شود.")
            return
    if key in ("cardgozar_callback_url", "cardgozar_secret_key") and value == "-":
        value = ""
    if key == "cardgozar_callback_url" and value:
        sanitized = sanitize_callback_url(value)
        if sanitized is None:
            await message.answer(
                "❌ آدرس Callback نامعتبر است. کارت‌گذر استفاده از localhost، دامنه‌های محلی (.local/.internal) "
                "یا آی‌پی‌های خصوصی را مسدود می‌کند.\n"
                "لطفاً یک آدرس عمومی معتبر با http:// یا https:// وارد کنید یا برای پاک‌کردن علامت - بفرستید:"
            )
            return
        value = sanitized
    if key == "trial_extra_message" and value == "-":
        value = ""

    await db.set_setting(key, value)
    await state.clear()

    label = _SETTINGS_META.get(key, {}).get("label", key)
    extra_note = ""
    if key == "auto_payment_port":
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "restart", "bananabot-webhook",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=15)
            extra_note = (
                "\n\n♻️ سرویس وبهوک پرداخت خودکار ری‌استارت شد و از همین الان روی پورت جدید گوش می‌دهد. "
                "فراموش نکنید این پورت را در فایروال سرور هم باز کنید."
                if proc.returncode == 0 else
                "\n\n⚠️ ری‌استارت خودکار سرویس ناموفق بود. دستی اجرا کنید: "
                "systemctl restart bananabot-webhook"
            )
        except Exception:
            extra_note = (
                "\n\n⚠️ نتوانستم سرویس را خودکار ری‌استارت کنم. دستی اجرا کنید: "
                "systemctl restart bananabot-webhook"
            )

    await message.answer(
        f"✅ {label} با موفقیت ذخیره شد.\n"
        f"مقدار جدید: <code>{html.escape(value)}</code>{extra_note}",
        reply_markup=admin_menu(),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm_app_list")
async def adm_app_list(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    await state.clear()
    db = get_db()
    items = await db.get_trial_apps()
    text = (
        f"📲 مدیریت نرم‌افزارهای دانلود اکانت تست\n\n"
        f"تعداد نرم‌افزارهای ثبت‌شده: {len(items)}\n\n"
        "این نرم‌افزارها به‌صورت دکمه‌ی شیشه‌ای کنار «اکانت تست» به کاربر نمایش داده می‌شوند."
    )
    await callback.message.edit_text(text, reply_markup=admin_trial_apps_inline(items))
    await callback.answer()


@router.callback_query(F.data == "adm_app_add")
async def adm_app_add_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminTrialAppForm.button_text)
    await callback.message.answer(
        "📲 متن دکمه‌ی این نرم‌افزار را وارد کنید:\n(مثال: 📲 دانلود نرم‌افزار اندروید)",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminTrialAppForm.button_text)
@admin_only
async def adm_app_add_button_text(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("❌ متن دکمه نمی‌تواند خالی باشد. دوباره وارد کنید:")
        return
    await state.update_data(button_text=text)
    await state.set_state(AdminTrialAppForm.file)
    await message.answer(
        f"✅ متن دکمه ثبت شد: «{text}»\n\n"
        "📎 حالا فایل نصبی این نرم‌افزار را از کانال به ربات فوروارد کنید یا مستقیم به‌صورت داکیومنت ارسال کنید:"
    )


@router.message(AdminTrialAppForm.file)
@admin_only
async def adm_app_add_file(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    document = message.document
    if not document:
        await message.answer("❌ لطفاً فایل را به‌صورت داکیومنت فوروارد یا ارسال کنید.")
        return
    await state.update_data(file_id=document.file_id, file_name=document.file_name or "app.apk")
    await state.set_state(AdminTrialAppForm.caption)
    await message.answer(
        "📝 کپشن (توضیح) این فایل را وارد کنید؛ این متن همراه فایل برای کاربر ارسال می‌شود.\n"
        "اگر کپشن نمی‌خواهید، علامت - را بفرستید."
    )


@router.message(AdminTrialAppForm.caption)
@admin_only
async def adm_app_add_caption(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    caption = (message.text or "").strip()
    if caption == "-":
        caption = ""
    data = await state.get_data()
    db = get_db()
    app_id = await db.add_trial_app(data["button_text"], data["file_id"], data["file_name"], caption)
    await state.clear()
    await message.answer(
        f"✅ نرم‌افزار «{data['button_text']}» با موفقیت اضافه شد! (شناسه: {app_id})",
        reply_markup=admin_menu(),
    )


@router.callback_query(F.data.startswith("adm_app_view:"))
async def adm_app_view(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    app_id = int(callback.data.split(":")[1])
    db = get_db()
    item = await db.get_trial_app(app_id)
    if not item:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = (
        f"📲 {item['button_text']}\n\n"
        f"📄 فایل: <code>{html.escape(item['file_name'])}</code>\n"
        f"📝 کپشن: {html.escape(item['caption']) or '—'}"
    )
    await callback.message.edit_text(text, reply_markup=admin_trial_app_detail_inline(app_id), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("adm_app_editbtn:"))
async def adm_app_editbtn_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    app_id = int(callback.data.split(":")[1])
    await state.update_data(app_id=app_id)
    await state.set_state(AdminTrialAppEditForm.button_text)
    await callback.message.answer("متن دکمه‌ی جدید را وارد کنید:", reply_markup=cancel_kb())
    await callback.answer()


@router.message(AdminTrialAppEditForm.button_text)
@admin_only
async def adm_app_editbtn_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("❌ متن دکمه نمی‌تواند خالی باشد. دوباره وارد کنید:")
        return
    data = await state.get_data()
    db = get_db()
    await db.update_trial_app(data["app_id"], button_text=text)
    await state.clear()
    await message.answer("✅ متن دکمه بروزرسانی شد.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("adm_app_editcap:"))
async def adm_app_editcap_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    app_id = int(callback.data.split(":")[1])
    await state.update_data(app_id=app_id)
    await state.set_state(AdminTrialAppEditForm.caption)
    await callback.message.answer(
        "کپشن جدید را وارد کنید (برای حذف کپشن، علامت - را بفرستید):",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminTrialAppEditForm.caption)
@admin_only
async def adm_app_editcap_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    caption = (message.text or "").strip()
    if caption == "-":
        caption = ""
    data = await state.get_data()
    db = get_db()
    await db.update_trial_app(data["app_id"], caption=caption)
    await state.clear()
    await message.answer("✅ کپشن بروزرسانی شد.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("adm_app_editfile:"))
async def adm_app_editfile_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    app_id = int(callback.data.split(":")[1])
    await state.update_data(app_id=app_id)
    await state.set_state(AdminTrialAppEditForm.file)
    await callback.message.answer(
        "فایل جدید را از کانال فوروارد کنید یا مستقیم به‌صورت داکیومنت ارسال کنید:",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminTrialAppEditForm.file)
@admin_only
async def adm_app_editfile_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    document = message.document
    if not document:
        await message.answer("❌ لطفاً فایل را به‌صورت داکیومنت فوروارد یا ارسال کنید.")
        return
    data = await state.get_data()
    db = get_db()
    await db.update_trial_app(
        data["app_id"], file_id=document.file_id, file_name=document.file_name or "app.apk"
    )
    await state.clear()
    await message.answer("✅ فایل بروزرسانی شد.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("adm_app_del:"))
async def adm_app_delete(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    app_id = int(callback.data.split(":")[1])
    db = get_db()
    item = await db.get_trial_app(app_id)
    name = item["button_text"] if item else f"#{app_id}"
    await db.delete_trial_app(app_id)
    items = await db.get_trial_apps()
    await callback.message.edit_text(
        f"🗑 نرم‌افزار «{name}» حذف شد.\n\n"
        f"📲 مدیریت نرم‌افزارهای دانلود اکانت تست\nتعداد: {len(items)}",
        reply_markup=admin_trial_apps_inline(items),
    )
    await callback.answer("✅ حذف شد.")


# --- کانال اجباری (فلو دو مرحله‌ای) ---
@router.callback_query(F.data == "set_channel")
async def set_channel_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminChannelForm.channel_id)
    await callback.message.answer(
        "🔒 آیدی یا یوزرنیم کانال را برای بررسی عضویت ارسال کنید.\n"
        "مثال: @your_channel یا -1001234567890 (آیدی عددی برای کانال خصوصی)\n\n"
        "⚠️ ربات باید ادمین همان کانال باشد تا بتواند عضویت کاربران را چک کند.\n"
        "برای غیرفعال‌کردن عضویت اجباری، علامت - را بفرستید.",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminChannelForm.channel_id)
@admin_only
async def set_channel_id(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    text = (message.text or "").strip()
    db = get_db()
    if text == "-":
        await db.set_setting("channel_required", "")
        await db.set_setting("channel_invite_link", "")
        await state.clear()
        await message.answer("✅ عضویت اجباری غیرفعال شد.", reply_markup=admin_menu())
        return

    await state.update_data(channel_id=text)
    await state.set_state(AdminChannelForm.invite_link)
    await message.answer(
        "🔗 حالا لینک عضویت کانال (همانی که برای کاربران نمایش داده می‌شود) را ارسال کنید.\n"
        "مثال: https://t.me/your_channel\n"
        "یا برای کانال خصوصی: https://t.me/+AbCdEfGhIjKlMnOpQr\n\n"
        "اگر می‌خواهید فقط آیدی ثبت شود بدون نمایش دکمه لینک، علامت - را بفرستید."
    )


@router.message(AdminChannelForm.invite_link)
@admin_only
async def set_channel_invite_link(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    text = (message.text or "").strip()
    invite_link = "" if text == "-" else text
    if invite_link and not (invite_link.startswith("http://") or invite_link.startswith("https://")):
        await message.answer("❌ لینک باید با http:// یا https:// شروع شود. دوباره ارسال کنید یا - را بفرستید.")
        return

    data = await state.get_data()
    db = get_db()
    await db.set_setting("channel_required", data["channel_id"])
    await db.set_setting("channel_invite_link", invite_link)
    await state.clear()
    await message.answer(
        f"✅ عضویت اجباری تنظیم شد.\nکانال: {data['channel_id']}\nلینک: {invite_link or '—'}",
        reply_markup=admin_menu(),
    )


@router.message(Command("set"))
async def admin_set_setting(message: Message):
    """دستور مستقیم /set برای تغییر تنظیم — هنوز کار می‌کند."""
    if message.from_user.id not in get_settings().admin_ids:
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await message.answer("استفاده: /set [key] [value]")
        return
    db = get_db()
    await db.set_setting(parts[1], parts[2])
    await message.answer(f"✅ {parts[1]} بروز شد.")


# --- Tutorials admin ---
@router.message(F.text == t("admin_tutorials"))
async def admin_tutorials(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    items = await db.get_tutorials()
    count = len(items)
    text = f"📖 مدیریت آموزش‌ها\n\nتعداد آموزش‌های ثبت‌شده: {count}"
    await message.answer(text, reply_markup=admin_tutorials_inline(items))


@router.callback_query(F.data == "adm_tut_list")
async def adm_tut_list(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    items = await db.get_tutorials()
    count = len(items)
    text = f"📖 مدیریت آموزش‌ها\n\nتعداد آموزش‌های ثبت‌شده: {count}"
    await callback.message.edit_text(text, reply_markup=admin_tutorials_inline(items))
    await callback.answer()


@router.callback_query(F.data == "adm_tut_add")
async def adm_tut_add_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminTutorialForm.title)
    await callback.message.answer(
        "📖 عنوان آموزش را وارد کنید:\n(مثال: آموزش اتصال در اندروید)",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminTutorialForm.title)
@admin_only
async def adm_tut_title(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("❌ عنوان نمی‌تواند خالی باشد. دوباره وارد کنید:")
        return
    await state.update_data(title=title)
    await state.set_state(AdminTutorialForm.content)
    await message.answer(
        f"✅ عنوان ثبت شد: «{title}»\n\n📝 حالا متن آموزش را وارد کنید:\n"
        "(می‌توانید از فرمت‌بندی Markdown مثل **bold** یا `code` استفاده کنید)"
    )


@router.message(AdminTutorialForm.content)
@admin_only
async def adm_tut_content(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    content = (message.text or "").strip()
    if not content:
        await message.answer("❌ متن آموزش نمی‌تواند خالی باشد. دوباره وارد کنید:")
        return
    data = await state.get_data()
    db = get_db()
    tid = await db.add_tutorial(data["title"], content)
    await state.clear()
    await message.answer(
        f"✅ آموزش «{data['title']}» با موفقیت اضافه شد! (شناسه: {tid})",
        reply_markup=admin_menu(),
    )


@router.callback_query(F.data.startswith("adm_tut_view:"))
async def adm_tut_view(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    item = await db._fetchone("SELECT * FROM tutorials WHERE id = ?", (tid,))
    if not item:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = f"📖 {item['title']}\n\n{item['content']}"
    await callback.message.edit_text(text, reply_markup=admin_tutorial_detail_inline(tid))
    await callback.answer()


@router.callback_query(F.data.startswith("adm_tut_del:"))
async def adm_tut_delete(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    tid = int(callback.data.split(":")[1])
    db = get_db()
    item = await db._fetchone("SELECT * FROM tutorials WHERE id = ?", (tid,))
    title = item["title"] if item else f"#{tid}"
    await db.delete_tutorial(tid)
    items = await db.get_tutorials()
    count = len(items)
    await callback.message.edit_text(
        f"🗑 آموزش «{title}» حذف شد.\n\n📖 مدیریت آموزش‌ها\nتعداد: {count}",
        reply_markup=admin_tutorials_inline(items),
    )
    await callback.answer("✅ حذف شد.")


# ===================== COUPON MANAGEMENT =====================

import random
import string

def _gen_coupon_code(length: int = 8) -> str:
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=length))


def _coupon_detail_text(c: dict) -> str:
    dtype = "درصد" if c["discount_type"] == "percent" else "تومان ثابت"
    utype = {
        "unlimited": "نامحدود",
        "once_per_user": "یک بار برای هر کاربر",
        "one_time": "یک بار کلی",
    }.get(c["usage_type"], c["usage_type"])
    max_u = f"{c['max_uses']} بار" if c["max_uses"] > 0 else "نامحدود"
    status = "✅ فعال" if c["is_active"] else "🚫 غیرفعال"
    exp = c["expires_at"] or "ندارد"
    return (
        f"🎟 کوپن: {c['code']}\n"
        f"💸 تخفیف: {c['discount_value']} {dtype}\n"
        f"🔁 نوع استفاده: {utype}\n"
        f"🔢 حداکثر استفاده: {max_u}\n"
        f"📊 استفاده‌شده: {c['used_count']} بار\n"
        f"📅 انقضا: {exp}\n"
        f"وضعیت: {status}"
    )


@router.message(F.text == t("admin_coupons"))
async def admin_coupons(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    coupons = await db.get_coupons()
    text = f"🎟 مدیریت کوپن‌های تخفیف\n\nتعداد: {len(coupons)}"
    await message.answer(text, reply_markup=admin_coupons_inline(coupons))


@router.callback_query(F.data == "adm_coup_list")
async def adm_coup_list(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    coupons = await db.get_coupons()
    await callback.message.edit_text(
        f"🎟 مدیریت کوپن‌های تخفیف\n\nتعداد: {len(coupons)}",
        reply_markup=admin_coupons_inline(coupons),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_coup:"))
async def adm_coup_detail(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    cid = int(callback.data.split(":")[1])
    db = get_db()
    c = await db.get_coupon(cid)
    if not c:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(_coupon_detail_text(c), reply_markup=admin_coupon_detail_inline(c))
    await callback.answer()


# --- Add coupon flow ---

@router.callback_query(F.data == "adm_coup_add")
async def adm_coup_add_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    await state.set_state(AdminCouponForm.code_mode)
    await callback.message.answer(
        "🎟 ساخت کوپن جدید\n\nکد کوپن چگونه باشد؟",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✍️ وارد کردن دستی", callback_data="coup_mode:manual")],
            [InlineKeyboardButton(text="🎲 تولید خودکار (رندوم)", callback_data="coup_mode:random")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("coup_mode:"), AdminCouponForm.code_mode)
@admin_only
async def adm_coup_mode(callback: CallbackQuery, state: FSMContext):
    mode = callback.data.split(":")[1]
    if mode == "random":
        code = _gen_coupon_code()
        await state.update_data(code=code)
        await state.set_state(AdminCouponForm.discount_type)
        await callback.message.edit_text(
            f"✅ کد تولید شد: <code>{code}</code>\n\nنوع تخفیف را انتخاب کنید:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📉 درصدی (%)", callback_data="coup_dtype:percent")],
                [InlineKeyboardButton(text="💵 مبلغ ثابت (تومان)", callback_data="coup_dtype:fixed")],
            ]),
        )
    else:
        await state.update_data(code=None)
        await state.set_state(AdminCouponForm.code)
        await callback.message.edit_text("✍️ کد کوپن دلخواه را وارد کنید (حروف انگلیسی/عدد):")
    await callback.answer()


@router.message(AdminCouponForm.code)
@admin_only
async def adm_coup_code(message: Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    if not code or len(code) < 3:
        await message.answer("❌ کد باید حداقل ۳ کاراکتر باشد. دوباره وارد کنید:")
        return
    db = get_db()
    existing = await db.get_coupon_by_code(code)
    if existing:
        await message.answer("❌ این کد قبلاً ثبت شده. کد دیگری وارد کنید:")
        return
    await state.update_data(code=code)
    await state.set_state(AdminCouponForm.discount_type)
    await message.answer(
        f"✅ کد: <code>{code}</code>\n\nنوع تخفیف را انتخاب کنید:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📉 درصدی (%)", callback_data="coup_dtype:percent")],
            [InlineKeyboardButton(text="💵 مبلغ ثابت (تومان)", callback_data="coup_dtype:fixed")],
        ]),
    )


@router.callback_query(F.data.startswith("coup_dtype:"), AdminCouponForm.discount_type)
@admin_only
async def adm_coup_dtype(callback: CallbackQuery, state: FSMContext):
    dtype = callback.data.split(":")[1]
    await state.update_data(discount_type=dtype)
    await state.set_state(AdminCouponForm.discount_value)
    unit = "درصد (۱ تا ۱۰۰)" if dtype == "percent" else "مبلغ به تومان"
    await callback.message.edit_text(f"💸 مقدار تخفیف را وارد کنید ({unit}):")
    await callback.answer()


@router.message(AdminCouponForm.discount_value)
@admin_only
async def adm_coup_dvalue(message: Message, state: FSMContext):
    try:
        val = int((message.text or "").strip().replace(",", ""))
        assert val > 0
    except (ValueError, AssertionError):
        await message.answer("❌ عدد معتبر وارد کنید:")
        return
    data = await state.get_data()
    if data.get("discount_type") == "percent" and val > 100:
        await message.answer("❌ درصد نمی‌تواند بیشتر از ۱۰۰ باشد:")
        return
    await state.update_data(discount_value=val)
    await state.set_state(AdminCouponForm.usage_type)
    await message.answer(
        "🔁 نوع استفاده از کوپن را انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="♾ نامحدود (همه کاربران، هر بار)", callback_data="coup_utype:unlimited")],
            [InlineKeyboardButton(text="👤 یک بار برای هر کاربر", callback_data="coup_utype:once_per_user")],
            [InlineKeyboardButton(text="1️⃣ فقط یک بار کلی", callback_data="coup_utype:one_time")],
        ]),
    )


@router.callback_query(F.data.startswith("coup_utype:"), AdminCouponForm.usage_type)
@admin_only
async def adm_coup_utype(callback: CallbackQuery, state: FSMContext):
    utype = callback.data.split(":")[1]
    await state.update_data(usage_type=utype)
    await state.set_state(AdminCouponForm.max_uses)
    await callback.message.edit_text(
        "🔢 حداکثر تعداد کل استفاده را وارد کنید:\n(۰ = نامحدود)"
    )
    await callback.answer()


@router.message(AdminCouponForm.max_uses)
@admin_only
async def adm_coup_maxuses(message: Message, state: FSMContext):
    try:
        max_u = int((message.text or "").strip())
        assert max_u >= 0
    except (ValueError, AssertionError):
        await message.answer("❌ عدد صحیح (۰ یا بیشتر) وارد کنید:")
        return
    data = await state.get_data()
    db = get_db()
    cid = await db.add_coupon(
        code=data["code"],
        discount_type=data["discount_type"],
        discount_value=data["discount_value"],
        usage_type=data["usage_type"],
        max_uses=max_u,
    )
    await state.clear()
    coupon = await db.get_coupon(cid)
    await message.answer(
        f"✅ کوپن با موفقیت ساخته شد!\n\n{_coupon_detail_text(coupon)}",
        reply_markup=admin_menu(),
    )


# --- Toggle / Delete ---

@router.callback_query(F.data.startswith("adm_coup_en:"))
async def adm_coup_enable(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    cid = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_coupon(cid, is_active=1)
    c = await db.get_coupon(cid)
    await callback.message.edit_text(_coupon_detail_text(c), reply_markup=admin_coupon_detail_inline(c))
    await callback.answer("✅ کوپن فعال شد.")


@router.callback_query(F.data.startswith("adm_coup_dis:"))
async def adm_coup_disable(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    cid = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_coupon(cid, is_active=0)
    c = await db.get_coupon(cid)
    await callback.message.edit_text(_coupon_detail_text(c), reply_markup=admin_coupon_detail_inline(c))
    await callback.answer("🚫 کوپن غیرفعال شد.")


@router.callback_query(F.data.startswith("adm_coup_del:"))
async def adm_coup_delete(callback: CallbackQuery):
    if callback.from_user.id not in get_settings().admin_ids:
        return
    cid = int(callback.data.split(":")[1])
    db = get_db()
    c = await db.get_coupon(cid)
    code = c["code"] if c else f"#{cid}"
    await db.delete_coupon(cid)
    coupons = await db.get_coupons()
    await callback.message.edit_text(
        f"🗑 کوپن «{code}» حذف شد.\n\n🎟 مدیریت کوپن‌ها\nتعداد: {len(coupons)}",
        reply_markup=admin_coupons_inline(coupons),
    )
    await callback.answer("✅ حذف شد.")


# ═══════════════════════════ Reseller management ═══════════════════════════
# پلن‌های نمایندگی (مدیریت مثل محصولات) + بررسی نمایندگان فعلی

@router.message(F.text == t("admin_reseller"))
async def admin_reseller_menu(message: Message):
    if message.from_user.id not in get_settings().admin_ids:
        return
    db = get_db()
    plans = await db.get_reseller_plans(active_only=False)
    await message.answer(
        "🤝 مدیریت نمایندگی\n\nپلن‌های نمایندگی:",
        reply_markup=reseller_plans_admin_inline(plans),
    )


@router.callback_query(F.data == "admin_resplans_back")
@admin_only
async def admin_resplans_back(callback: CallbackQuery):
    db = get_db()
    plans = await db.get_reseller_plans(active_only=False)
    await callback.message.edit_text(
        "🤝 مدیریت نمایندگی\n\nپلن‌های نمایندگی:",
        reply_markup=reseller_plans_admin_inline(plans),
    )
    await callback.answer()


@router.callback_query(F.data == "add_resplan")
@admin_only
async def add_resplan_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminResellerPlanForm.name)
    await callback.message.answer("📝 نام پلن نمایندگی:", reply_markup=cancel_kb())
    await callback.answer()


@router.message(AdminResellerPlanForm.name)
@admin_only
async def add_resplan_name(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    await state.update_data(name=message.text.strip())
    db = get_db()
    panels = await db.get_panels()
    if not panels:
        await state.clear()
        await message.answer("❌ ابتدا یک پنل اضافه کنید.", reply_markup=admin_menu())
        return
    lines = "\n".join(f"{p['id']}: {p['name']}" for p in panels)
    await state.set_state(AdminResellerPlanForm.panel_id)
    await message.answer(f"🖥 ID پنل را انتخاب کنید:\n{lines}")


@router.message(AdminResellerPlanForm.panel_id)
@admin_only
async def add_resplan_panel(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    pid = parse_positive_int(message.text)
    if not pid:
        await message.answer("❌ ID نامعتبر")
        return
    await state.update_data(panel_id=pid)
    await state.set_state(AdminResellerPlanForm.volume_gb)
    await message.answer("📊 حجم کل نمایندگی (GB):")


@router.message(AdminResellerPlanForm.volume_gb)
@admin_only
async def add_resplan_volume(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    vol = parse_positive_float(message.text)
    if not vol:
        await message.answer("❌ مقدار نامعتبر")
        return
    await state.update_data(volume_gb=vol)
    await state.set_state(AdminResellerPlanForm.duration_days)
    await message.answer("⏱ مدت اعتبار نمایندگی (روز):")


@router.message(AdminResellerPlanForm.duration_days)
@admin_only
async def add_resplan_days(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    days = parse_positive_int(message.text)
    if not days:
        await message.answer("❌ مقدار نامعتبر")
        return
    await state.update_data(duration_days=days)
    await state.set_state(AdminResellerPlanForm.price)
    await message.answer("💰 قیمت (تومان):")


@router.message(AdminResellerPlanForm.price)
@admin_only
async def add_resplan_price(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return
    price = parse_positive_int(message.text)
    if not price:
        await message.answer("❌ مقدار نامعتبر")
        return
    data = await state.get_data()
    db = get_db()
    pid = await db.add_reseller_plan(
        data["name"], data["panel_id"], data["volume_gb"], data["duration_days"], price,
    )
    await state.clear()
    await message.answer(f"✅ پلن نمایندگی با موفقیت اضافه شد.\nID: {pid}", reply_markup=admin_menu())


def _resplan_detail_text(plan: dict) -> str:
    return (
        f"🤝 {plan['name']}\n"
        f"📊 {plan['volume_gb']} GB / {plan['duration_days']} روز\n"
        f"💰 {plan['price']:,} تومان\n"
        f"📡 {plan.get('panel_name', '')}\n"
        f"وضعیت: {'✅ فعال' if plan.get('is_active') else '🚫 غیرفعال'}"
    )


@router.callback_query(F.data.startswith("resplan:"))
@admin_only
async def resplan_detail(callback: CallbackQuery):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        _resplan_detail_text(plan), reply_markup=reseller_plan_actions_inline(plan),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("resplan_en:"))
@admin_only
async def resplan_enable(callback: CallbackQuery):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_reseller_plan(plan_id, is_active=1)
    plan = await db.get_reseller_plan(plan_id)
    await callback.message.edit_text(
        _resplan_detail_text(plan), reply_markup=reseller_plan_actions_inline(plan),
    )
    await callback.answer("✅ پلن فعال شد.")


@router.callback_query(F.data.startswith("resplan_dis:"))
@admin_only
async def resplan_disable(callback: CallbackQuery):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.update_reseller_plan(plan_id, is_active=0)
    plan = await db.get_reseller_plan(plan_id)
    await callback.message.edit_text(
        _resplan_detail_text(plan), reply_markup=reseller_plan_actions_inline(plan),
    )
    await callback.answer("🚫 پلن غیرفعال شد.")


@router.callback_query(F.data.startswith("resplan_del_yes:"))
@admin_only
async def resplan_delete_confirmed(callback: CallbackQuery):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    try:
        await db.delete_reseller_plan(plan_id)
    except Exception:
        await callback.answer(
            "❌ این پلن توسط نماینده‌ای استفاده شده و قابل حذف کامل نیست. "
            "می‌توانید به جای آن آن را غیرفعال کنید.",
            show_alert=True,
        )
        return
    plans = await db.get_reseller_plans(active_only=False)
    await callback.message.edit_text(
        "✅ پلن حذف شد.\n\n🤝 پلن‌های نمایندگی:", reply_markup=reseller_plans_admin_inline(plans),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("resplan_del_no:"))
@admin_only
async def resplan_delete_cancelled(callback: CallbackQuery):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        _resplan_detail_text(plan), reply_markup=reseller_plan_actions_inline(plan),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("resplan_del:"))
@admin_only
async def resplan_delete_ask(callback: CallbackQuery):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ آیا از حذف کامل پلن «{plan['name']}» مطمئن هستید؟\nاین عملیات قابل بازگشت نیست.",
        reply_markup=reseller_plan_delete_confirm_inline(plan_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("resplan_edit:"))
@admin_only
async def resplan_edit_menu(callback: CallbackQuery):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.edit_text(
        f"✏️ ویرایش پلن «{plan['name']}»\nکدام فیلد را می‌خواهید ویرایش کنید؟",
        reply_markup=reseller_plan_edit_menu_inline(plan_id),
    )
    await callback.answer()


_RESPLAN_EDIT_FIELD_PROMPTS = {
    "name": "📝 نام جدید را وارد کنید:",
    "volume_gb": "📊 حجم جدید را به GB وارد کنید:",
    "duration_days": "⏱ مدت جدید را به روز وارد کنید:",
    "price": "💰 قیمت جدید را به تومان وارد کنید:",
    "description": "📝 توضیحات جدید را وارد کنید:",
    "panel_id": "🖥 ID پنل جدید را وارد کنید (از لیست پنل‌ها):",
}


@router.callback_query(F.data.startswith("resplan_editf:"))
@admin_only
async def resplan_edit_field_start(callback: CallbackQuery, state: FSMContext):
    _, plan_id, field = callback.data.split(":")
    plan_id = int(plan_id)
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پیدا نشد", show_alert=True)
        return

    prompt = _RESPLAN_EDIT_FIELD_PROMPTS.get(field)
    if not prompt:
        await callback.answer("نامعتبر", show_alert=True)
        return

    if field == "panel_id":
        panels = await db.get_panels()
        lines = "\n".join(f"{p['id']}: {p['name']}" for p in panels)
        prompt = f"{prompt}\n{lines}"

    await state.update_data(plan_id=plan_id, field=field)
    await state.set_state(AdminResellerPlanEditForm.value)
    await callback.message.answer(prompt, reply_markup=cancel_kb())
    await callback.answer()


@router.message(AdminResellerPlanEditForm.value)
@admin_only
async def resplan_edit_field_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    data = await state.get_data()
    plan_id = data["plan_id"]
    field = data["field"]
    raw = (message.text or "").strip()

    if field == "volume_gb":
        value = parse_positive_float(raw)
        if value is None:
            await message.answer("❌ مقدار نامعتبر. دوباره وارد کنید:")
            return
    elif field in ("duration_days", "price", "panel_id"):
        value = parse_positive_int(raw)
        if value is None:
            await message.answer("❌ مقدار نامعتبر. دوباره وارد کنید:")
            return
    else:
        if not raw:
            await message.answer("❌ مقدار نمی‌تواند خالی باشد. دوباره وارد کنید:")
            return
        value = raw

    db = get_db()
    if field == "panel_id":
        panel = await db.get_panel(value)
        if not panel:
            await message.answer("❌ پنلی با این ID پیدا نشد. دوباره وارد کنید:")
            return

    await db.update_reseller_plan(plan_id, **{field: value})
    await state.clear()
    plan = await db.get_reseller_plan(plan_id)
    await message.answer("✅ پلن بروزرسانی شد.", reply_markup=admin_menu())
    await message.answer(_resplan_detail_text(plan), reply_markup=reseller_plan_actions_inline(plan))


# --- بررسی نمایندگان توسط ادمین‌های اصلی ---

@router.callback_query(F.data == "resellers_list")
@admin_only
async def resellers_list(callback: CallbackQuery):
    db = get_db()
    resellers = await db.get_all_resellers()
    if not resellers:
        await callback.answer("📭 هنوز هیچ نماینده‌ای وجود ندارد.", show_alert=True)
        return
    await callback.message.edit_text(
        f"📋 لیست نمایندگان (تعداد: {len(resellers)})",
        reply_markup=resellers_admin_inline(resellers),
    )
    await callback.answer()


async def _reseller_detail_text(db, reseller: dict) -> str:
    now = int(time.time())
    expired = bool(reseller["expires_at"]) and reseller["expires_at"] < now
    used = await db.get_reseller_used_gb(reseller["id"])
    configs_count = await db.get_reseller_configs_count(reseller["id"])
    uname = f"@{reseller['username']}" if reseller.get("username") else "—"

    if reseller["expires_at"]:
        exp_text = "منقضی‌شده" if expired else datetime.fromtimestamp(reseller["expires_at"]).strftime("%Y-%m-%d %H:%M")
    else:
        exp_text = "نامحدود"

    status = "🚫 غیرفعال‌شده توسط ادمین" if reseller["status"] != "active" else ("⛔️ منقضی شده" if expired else "✅ فعال")

    return (
        f"🤝 نماینده #{reseller['id']}\n"
        f"👤 {reseller.get('full_name') or uname} | {uname} | {reseller['telegram_id']}\n"
        f"📦 پلن: {reseller.get('plan_name') or '—'}\n"
        f"📊 حجم کل: {reseller['quota_gb']} GB\n"
        f"📈 حجم تخصیص‌یافته: {used:.2f} GB\n"
        f"📉 حجم باقیمانده: {max(0, reseller['quota_gb'] - used):.2f} GB\n"
        f"🧾 تعداد کانفیگ‌ها: {configs_count}\n"
        f"⏱ انقضا: {exp_text}\n"
        f"🗓 تاریخ ثبت: {reseller.get('created_at') or '—'}\n"
        f"وضعیت: {status}"
    )


@router.callback_query(F.data.startswith("resv:"))
@admin_only
async def reseller_detail(callback: CallbackQuery):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    reseller = await db.get_reseller(reseller_id)
    if not reseller:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = await _reseller_detail_text(db, reseller)
    await callback.message.edit_text(text, reply_markup=reseller_admin_detail_inline(reseller))
    await callback.answer()


@router.callback_query(F.data.startswith("resv_dis:"))
@admin_only
async def reseller_disable(callback: CallbackQuery):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.set_reseller_status(reseller_id, "disabled")
    reseller = await db.get_reseller(reseller_id)
    if reseller and reseller.get("telegram_id"):
        try:
            await callback.bot.send_message(
                reseller["telegram_id"],
                "🚫 حساب نمایندگی شما توسط ادمین غیرفعال شد. پنل تحت وب نمایندگی شما قفل شده است. "
                "برای اطلاعات بیشتر با پشتیبانی تماس بگیرید.",
            )
        except Exception:
            pass
    text = await _reseller_detail_text(db, reseller)
    await callback.message.edit_text(text, reply_markup=reseller_admin_detail_inline(reseller))
    await callback.answer("🚫 حساب نماینده غیرفعال شد.")


@router.callback_query(F.data.startswith("resv_en:"))
@admin_only
async def reseller_enable(callback: CallbackQuery):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    await db.set_reseller_status(reseller_id, "active")
    reseller = await db.get_reseller(reseller_id)
    if reseller and reseller.get("telegram_id"):
        try:
            await callback.bot.send_message(
                reseller["telegram_id"],
                "✅ حساب نمایندگی شما توسط ادمین دوباره فعال شد. اکنون می‌توانید از پنل تحت وب استفاده کنید.",
            )
        except Exception:
            pass
    text = await _reseller_detail_text(db, reseller)
    await callback.message.edit_text(text, reply_markup=reseller_admin_detail_inline(reseller))
    await callback.answer("✅ حساب نماینده فعال شد.")


# --- Manual quota/expiry correction (e.g. fixing a mistake at signup) ---

@router.callback_query(F.data.startswith("resv_editq:"))
@admin_only
async def reseller_edit_quota_start(callback: CallbackQuery, state: FSMContext):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    reseller = await db.get_reseller(reseller_id)
    if not reseller:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await state.update_data(reseller_id=reseller_id, field="quota_gb")
    await state.set_state(AdminResellerEditForm.value)
    await callback.message.answer(
        f"📊 حجم فعلی: {reseller['quota_gb']} GB\nحجم کل جدید را به GB وارد کنید:",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("resv_edite:"))
@admin_only
async def reseller_edit_expiry_start(callback: CallbackQuery, state: FSMContext):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    reseller = await db.get_reseller(reseller_id)
    if not reseller:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await state.update_data(reseller_id=reseller_id, field="expires_at")
    await state.set_state(AdminResellerEditForm.value)
    await callback.message.answer(
        "⏱ تعداد روز باقی‌مانده تا انقضا را از همین الان وارد کنید (0 = نامحدود):",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(AdminResellerEditForm.value)
@admin_only
async def reseller_edit_save(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=admin_menu())
        return

    data = await state.get_data()
    reseller_id = data["reseller_id"]
    field = data["field"]
    raw = (message.text or "").strip()

    if field == "quota_gb":
        value = parse_positive_float(raw)
        if value is None:
            await message.answer("❌ مقدار نامعتبر. یک عدد بزرگ‌تر از صفر برای حجم (GB) وارد کنید:")
            return
    else:  # expires_at, entered as "days from now"; 0 = unlimited
        try:
            days = int(raw.replace(",", "").replace(" ", ""))
            if days < 0:
                raise ValueError
        except ValueError:
            await message.answer("❌ مقدار نامعتبر. یک عدد صحیح (روز) وارد کنید؛ 0 برای نامحدود:")
            return
        value = int(time.time()) + days * 86400 if days > 0 else 0

    db = get_db()
    await db.update_reseller(reseller_id, **{field: value})
    await state.clear()
    reseller = await db.get_reseller(reseller_id)
    if not reseller:
        await message.answer("✅ بروزرسانی شد.", reply_markup=admin_menu())
        return
    text = await _reseller_detail_text(db, reseller)
    await message.answer("✅ نماینده بروزرسانی شد.", reply_markup=admin_menu())
    await message.answer(text, reply_markup=reseller_admin_detail_inline(reseller))


# --- Full reseller deletion ---

@router.callback_query(F.data.startswith("resv_del:"))
@admin_only
async def reseller_delete_ask(callback: CallbackQuery):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    reseller = await db.get_reseller(reseller_id)
    if not reseller:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    uname = f"@{reseller['username']}" if reseller.get("username") else (reseller.get("full_name") or reseller["telegram_id"])
    configs_count = await db.get_reseller_configs_count(reseller_id)
    if configs_count:
        text = (
            f"⚠️ نماینده «{uname}» دارای {configs_count} کانفیگ فعال است.\n"
            "با تأیید، همه‌ی این کانفیگ‌ها هم از روی پنل VPN و هم از سیستم ربات حذف می‌شوند "
            "و مشتریان این نماینده قطع سرویس خواهند شد.\n\n"
            "⚠️ این عملیات قابل بازگشت نیست. آیا مطمئن هستید؟"
        )
    else:
        text = (
            f"⚠️ آیا از حذف کامل نماینده «{uname}» مطمئن هستید؟\n"
            "این نماینده هیچ کانفیگ فعالی ندارد.\n\n"
            "⚠️ این عملیات قابل بازگشت نیست."
        )
    await callback.message.edit_text(text, reply_markup=reseller_delete_confirm_inline(reseller_id))
    await callback.answer()


@router.callback_query(F.data.startswith("resv_del_yes:"))
@admin_only
async def reseller_delete_confirmed(callback: CallbackQuery):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    reseller = await db.get_reseller(reseller_id)
    if not reseller:
        await callback.answer("پیدا نشد", show_alert=True)
        return

    # Best-effort removal of any live configs from the actual VPN panel
    # first. We deliberately don't let a panel-side failure block the
    # bot.db-level deletion (the admin explicitly asked to delete this
    # reseller), but we DO report which emails couldn't be auto-removed so
    # nothing is silently orphaned on the panel.
    configs = await db.get_reseller_configs(reseller_id, include_deleted=False)
    failed_emails = []
    if configs:
        async with XUIClient(reseller["panel_url"], reseller["api_token"]) as client:
            for cfg in configs:
                try:
                    await client.delete_client(cfg["email"])
                except Exception:
                    failed_emails.append(cfg["email"])

    await db.delete_reseller(reseller_id)

    if reseller.get("telegram_id"):
        try:
            await callback.bot.send_message(
                reseller["telegram_id"],
                "🗑 حساب نمایندگی شما توسط ادمین حذف شد. برای اطلاعات بیشتر با پشتیبانی تماس بگیرید.",
            )
        except Exception:
            pass

    if failed_emails:
        note = (
            f"✅ نماینده حذف شد، ولی حذف {len(failed_emails)} کانفیگ از روی پنل ناموفق بود "
            "(ممکن است لازم باشد دستی از پنل پاک شوند):\n" + "\n".join(f"• {e}" for e in failed_emails[:10])
        )
    else:
        note = "✅ نماینده و همه‌ی کانفیگ‌های آن با موفقیت حذف شدند."

    resellers = await db.get_all_resellers()
    if resellers:
        await callback.message.edit_text(
            note + "\n\n📋 لیست نمایندگان:", reply_markup=resellers_admin_inline(resellers),
        )
    else:
        await callback.message.edit_text(note + "\n\n📭 دیگر نماینده‌ای ثبت نشده است.")
    await callback.answer()


@router.callback_query(F.data.startswith("resv_del_no:"))
@admin_only
async def reseller_delete_cancelled(callback: CallbackQuery):
    reseller_id = int(callback.data.split(":")[1])
    db = get_db()
    reseller = await db.get_reseller(reseller_id)
    if not reseller:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = await _reseller_detail_text(db, reseller)
    await callback.message.edit_text(text, reply_markup=reseller_admin_detail_inline(reseller))
    await callback.answer()
