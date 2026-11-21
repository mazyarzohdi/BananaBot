"""User-facing bot handlers."""

import asyncio
import html
import logging
import random
import time
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from bot.keyboards import (
    admin_ticket_notify_inline,
    auto_payment_copy_inline,
    balance_inline,
    cancel_kb,
    cardgozar_invoice_inline,
    cardgozar_receipt_submitted_inline,
    channel_required_inline,
    complete_purchase_inline,
    confirm_buy_inline,
    faq_inline,
    insufficient_balance_inline,
    insufficient_balance_renew_inline,
    main_menu,
    panels_buy_inline,
    payment_actions_inline,
    payment_method_choice_inline,
    products_by_panel_inline,
    renew_complete_inline,
    renew_confirm_inline,
    reseller_complete_inline,
    reseller_confirm_inline,
    reseller_insufficient_balance_inline,
    reseller_plans_inline,
    reseller_status_inline,
    service_actions_inline,
    services_inline,
    support_menu_inline,
    ticket_detail_inline,
    ticket_list_inline,
    tutorials_inline,
)
from bot.messages import t
from config import get_settings
from database import get_db
from services.cardgozar import CardGozarClient, CardGozarError, is_cardgozar_paid
from services.order_fulfillment import fulfill_payment
from services.subscription import SubscriptionService
from utils.helpers import format_expiry, load_config_links, parse_positive_int

logger = logging.getLogger(__name__)
router = Router()
sub_service = SubscriptionService()


@router.callback_query(F.data == "noop")
async def user_noop_callback(callback: CallbackQuery):
    await callback.answer()

_user_locks: dict[int, asyncio.Lock] = {}


def _get_user_lock(user_id: int) -> asyncio.Lock:
    if user_id not in _user_locks:
        _user_locks[user_id] = asyncio.Lock()
    return _user_locks[user_id]


async def _reward_referral_and_notify(bot, db, buyer_user_id: int, purchase_amount: int, order_id: int | None, source: str):
    """بعد از هر خرید موفق (خرید جدید، تمدید سرویس، یا خرید/تمدید نمایندگی)
    صدا زده می‌شه. اگه خریدار با لینک معرفی وارد ربات شده باشه و سیستم
    رفرال فعال باشه، درصد/مبلغ پاداشی که ادمین از پنل تنظیمات مشخص کرده
    محاسبه و به کیف پول معرف واریز می‌شه و بلافاصله پیام واریزی هم براش
    ارسال می‌شه."""
    try:
        referral = await db.reward_referral_purchase(buyer_user_id, purchase_amount, order_id=order_id, source=source)
    except Exception:
        logger.exception("Referral purchase reward failed")
        return
    if not referral:
        return
    try:
        await bot.send_message(
            referral["referrer_telegram_id"],
            "🤝 پاداش معرفی\n\n"
            f"«{referral['referred_name']}» که با لینک معرفی شما وارد ربات شده، خریدی به مبلغ "
            f"{referral['purchase_amount']:,} تومان انجام داد.\n"
            f"💰 {referral['reward']:,} تومان پاداش معرفی به کیف پول شما واریز شد.\n"
            f"💳 موجودی جدید: {referral['referrer_new_balance']:,} تومان",
        )
    except Exception:
        pass


class DepositForm(StatesGroup):
    amount = State()


class ManualReceiptForm(StatesGroup):
    waiting_for_receipt = State()


class CouponForm(StatesGroup):
    code = State()


async def check_channel(member_check, user_id: int, channel: str) -> bool:
    if not channel:
        return True
    try:
        member = await member_check(chat_id=channel, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


AUTO_PAYMENT_EXPIRY_MINUTES = 20


def _expiry_timestamp() -> str:
    """20 minutes from now, formatted to match SQLite's datetime('now')
    (UTC, 'YYYY-MM-DD HH:MM:SS') so the two can be compared as strings."""
    dt = datetime.now(timezone.utc) + timedelta(minutes=AUTO_PAYMENT_EXPIRY_MINUTES)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


async def _generate_auto_payment_rial(db, base_amount_toman: int) -> int:
    """Turns a base amount in Toman (e.g. 65,000 تومان) into a unique RIAL
    amount the user must transfer instead (e.g. 656,755 ریال): converts to
    Rial (×10, since 1 Toman = 10 Rial) and replaces the last 4 digits with
    a random verification code, so the bank-SMS webhook can match this
    exact payment by amount alone, without the user typing any reference
    number. Retries if another currently-pending auto-payment happens to
    be expecting the exact same amount already."""
    base_rial = base_amount_toman * 10
    base_rial_truncated = (base_rial // 10000) * 10000
    for _ in range(50):
        code = random.randint(0, 9999)
        candidate = base_rial_truncated + code
        if not await db.expected_amount_taken(candidate):
            return candidate
    return base_rial_truncated + random.randint(0, 9999)  # extremely unlikely fallback


async def _send_card_payment_instructions(
    answer, db, user_id: int, base_amount: int, *,
    product_id: int | None = None, renew_sub_id: int | None = None,
    reseller_plan_id: int | None = None,
) -> int:
    """Creates the payment record and shows the user what to pay —
    branching on whether auto-payment (bank SMS matching) is currently
    enabled. `answer` is either `message.answer` or `callback.message.answer`.
    Returns the created payment's id."""
    settings = get_settings()
    card = (await db.get_setting("card_number", "")).strip() or (settings.card_number or "").strip()
    holder = (await db.get_setting("card_holder", "")).strip() or (settings.card_holder or "").strip()

    auto_enabled = (await db.get_setting("auto_payment_enabled", "0")) == "1"

    if auto_enabled:
        pay_amount_rial = await _generate_auto_payment_rial(db, base_amount)
        expires_at = _expiry_timestamp()
        payment_id = await db.create_payment(
            user_id, base_amount, "card", product_id=product_id, renew_sub_id=renew_sub_id,
            reseller_plan_id=reseller_plan_id,
            expected_amount=pay_amount_rial, expires_at=expires_at,
        )
        await answer(
            f"💳 لطفاً دقیقاً مبلغ زیر را به شماره کارت زیر واریز کنید:\n\n"
            f"مبلغ: *{pay_amount_rial:,} ریال*\n"
            f"شماره کارت: `{card}`\n"
            f"به نام: {holder}\n\n"
            f"⚠️ *مبلغ باید دقیقاً همین عدد باشد، نه یک ریال کمتر یا بیشتر.* "
            f"چهار رقم آخر مبلغ، شناسه‌ی پرداخت شماست و برای شناسایی خودکار واریزی شما استفاده می‌شود.\n"
            f"اگر مبلغ اشتباه واریز شود، سیستم نمی‌تواند پرداخت شما را تشخیص دهد و موجودی شما شارژ نخواهد شد.\n\n"
            f"✅ به محض ثبت تراکنش در بانک، ظرف چند ثانیه به‌صورت خودکار تأیید و موجودی شما شارژ می‌شود.\n"
            f"⏰ این مبلغ فقط تا {AUTO_PAYMENT_EXPIRY_MINUTES} دقیقه معتبر است.",
            parse_mode="Markdown",
            reply_markup=auto_payment_copy_inline(pay_amount_rial, card),
        )
        # کیبورد پایینی (انصراف) روی پیام بالا قابل تنظیم نیست چون خودش کیبورد
        # شیشه‌ای (inline) دارد؛ برای همین در یک پیام کوتاه جدا نشان داده می‌شود.
        await answer("برای انصراف از این پرداخت:", reply_markup=cancel_kb())
    else:
        payment_id = await db.create_payment(
            user_id, base_amount, "card", product_id=product_id, renew_sub_id=renew_sub_id,
            reseller_plan_id=reseller_plan_id,
        )
        await answer(
            t("deposit_card_info", amount=base_amount, card=card, holder=holder),
            parse_mode="Markdown",
        )
        await answer(
            "📸 لطفاً تصویر رسید پرداخت را ارسال کنید. به محض تأیید ادمین، موجودی شما شارژ "
            "می‌شود و می‌توانید همان خرید را تکمیل کنید.",
            reply_markup=cancel_kb(),
        )
    return payment_id


async def _get_payment_mode(db) -> str:
    """Returns the effective active payment method mode: 'both', 'cardgozar', 'card', or 'none'.
    If both CardGozar and manual card payments are enabled by the admin, both are shown.
    """
    mode = await db.get_setting("payment_method_mode", "both")
    if mode == "none":
        return "none"

    cg_enabled = (await db.get_setting("cardgozar_enabled", "1")) == "1"
    card_enabled = (await db.get_setting("card_payment_enabled", "1")) == "1"

    if cg_enabled and card_enabled:
        return "both"
    elif cg_enabled:
        return "cardgozar"
    elif card_enabled:
        return "card"
    else:
        return "none"


async def _initiate_cardgozar_payment(
    answer,
    db,
    user_id: int,
    amount_toman: int,
    *,
    product_id: int | None = None,
    renew_sub_id: int | None = None,
    reseller_plan_id: int | None = None,
    coupon_code: str | None = None,
    discount_amount: int = 0,
) -> int | None:
    """Creates a payment on CardGozar API and sends the invoice to the user."""
    api_key = await db.get_setting("cardgozar_api_key", "")
    secret_key = await db.get_setting("cardgozar_secret_key", "")
    cg_enabled = (await db.get_setting("cardgozar_enabled", "1")) == "1"

    if not cg_enabled or not api_key:
        await answer(t("cardgozar_not_configured"))
        return None

    # Resolve item description
    item_name = "افزایش موجودی کیف پول"
    if product_id:
        prod = await db.get_product(product_id)
        if prod:
            item_name = f"خرید سرویس {html.escape(prod['name'])}"
    elif renew_sub_id:
        item_name = f"تمدید سرویس #{renew_sub_id}"
    elif reseller_plan_id:
        plan = await db.get_reseller_plan(reseller_plan_id)
        if plan:
            item_name = f"خرید/تمدید نمایندگی {html.escape(plan['name'])}"

    callback_url = await db.get_setting("cardgozar_callback_url", "")
    if not callback_url:
        panel_url = (get_settings().panel_url or "").rstrip("/")
        if panel_url:
            callback_url = f"{panel_url}/api/payments/cardgozar/callback/"

    client = CardGozarClient(api_key=api_key, secret_key=secret_key)
    try:
        res = await client.create_payment(
            amount_toman=amount_toman,
            description=item_name,
            callback_url=callback_url or None,
        )
    except CardGozarError as exc:
        logger.error("CardGozar creation error for user %s: %s", user_id, exc)
        await answer(f"❌ خطا در ایجاد سفارش درگاه پرداخت کارت‌گذر:\n{html.escape(str(exc))}", parse_mode="HTML")
        return None
    except Exception as exc:
        logger.exception("Unexpected error initiating CardGozar payment")
        await answer(f"❌ خطا در اتصال به درگاه پرداخت: {html.escape(str(exc))}", parse_mode="HTML")
        return None

    order_token = res.get("order_token")
    payment_url = res.get("payment_url")
    final_amount_rial = int(res.get("final_amount") or res.get("final_amount_rials") or (amount_toman * 10))
    final_amount_toman = final_amount_rial // 10
    expires_in_secs = int(res.get("expires_in_seconds") or res.get("expires_in") or 1800)
    unique_code = str(res.get("unique_code") or str(final_amount_rial)[-4:])
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in_secs)
    expires_at_str = expires_at.strftime("%Y-%m-%d %H:%M:%S")

    payment_id = await db.create_payment(
        user_id=user_id,
        amount=amount_toman,
        payment_method="cardgozar",
        product_id=product_id,
        renew_sub_id=renew_sub_id,
        reseller_plan_id=reseller_plan_id,
        expires_at=expires_at_str,
        gateway_order_token=order_token,
        gateway_tracking_code=unique_code,
        gateway_payment_url=payment_url,
    )

    if coupon_code and discount_amount:
        await db._execute(
            "UPDATE payments SET coupon_code = ?, discount_amount = ? WHERE id = ?",
            (coupon_code, discount_amount, payment_id),
        )

    invoice_text = t(
        "cardgozar_invoice",
        item_name=item_name,
        base_amount=amount_toman,
        final_amount_toman=final_amount_toman,
        final_amount_rial=final_amount_rial,
        tracking_code=unique_code,
        expiry_minutes=expires_in_secs // 60,
    )

    await answer(
        invoice_text,
        reply_markup=cardgozar_invoice_inline(payment_url, payment_id),
        parse_mode="HTML",
    )
    await answer("برای انصراف از این پرداخت:", reply_markup=cancel_kb())
    return payment_id


def _build_product_preview(product: dict, coupon_code: str | None = None, discount_amount: int = 0):
    """Build the text + confirm/coupon keyboard shown before a purchase.

    Shared between the in-bot "buy:<id>" callback (tapping a product in the
    list) and the /start buy_<id> deep link (coming from the Mini App's
    خرید از ربات button), so both entry points show the exact same screen.
    """
    discount_amount = discount_amount or 0
    final_price = product["price"] - discount_amount
    text = (
        f"📦 {product['name']}\n"
        f"📊 حجم: {product['volume_gb']} GB\n"
        f"⏱ مدت: {product['duration_days']} روز\n"
        f"💰 قیمت: {product['price']:,} تومان\n"
        f"📡 پنل: {product['panel_name']}\n"
    )
    if coupon_code and discount_amount:
        text += f"🎟 کوپن: {coupon_code} (−{discount_amount:,} تومان)\n"
        text += f"💵 قیمت نهایی: {final_price:,} تومان\n"
    if product.get("description"):
        text += f"\n📝 {product['description']}"
    markup = confirm_buy_inline(
        product["id"],
        product.get("panel_id"),
        coupon_code=coupon_code,
        discount_amount=discount_amount,
    )
    return text, markup


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    db_user: dict,
    is_admin: bool,
    command: CommandObject,
    state: FSMContext,
):
    db = get_db()
    args = (command.args or "").strip()

    # /start always means "abandon whatever flow you were in and go to the
    # main menu" — without this, a state left over from e.g. an in-progress
    # deposit (DepositForm.amount) or coupon entry (CouponForm.code) would
    # keep intercepting the user's next message (any plain text, including
    # main-menu button taps) and misinterpret it as that flow's input
    # (e.g. "❌ مبلغ نامعتبر است" when tapping "📖 آموزش").
    await state.clear()
    await _cancel_dangling_payment(db_user)

    # Deep link from the Mini App's "خرید از ربات" button:
    # https://t.me/<bot>?start=buy_<product_id>
    if args.startswith("buy_"):
        raw_id = args[len("buy_"):]
        if raw_id.isdigit():
            settings = get_settings()
            channel = await db.get_setting("channel_required") or settings.required_channel
            if channel and not await check_channel(
                message.bot.get_chat_member, message.from_user.id, channel
            ):
                invite_link = await db.get_setting("channel_invite_link", "")
                await message.answer(
                    t("channel_required"),
                    reply_markup=channel_required_inline(invite_link, "recheck:buy"),
                )
                return
            product = await db.get_product(int(raw_id))
            if product and product.get("is_active"):
                text, markup = _build_product_preview(product)
                await message.answer(text, reply_markup=markup)
                return
            await message.answer("❌ این محصول یافت نشد یا دیگر فعال نیست.")
            return

    # Deep link from the Mini App's wallet page "ارسال رسید در ربات" button:
    # https://t.me/<bot>?start=deposit
    if args == "deposit":
        await _start_deposit_flow(message.answer, state)
        return

    # Deep link from a referral share link: https://t.me/<bot>?start=ref_<referral_code>
    # (کد کوتاه و تصادفی — نه آیدی عددی تلگرام، تا لینک قابل‌حدس/شمارش نباشه)
    if args.startswith("ref_"):
        raw_ref = args[len("ref_"):]
        referrer = await db.get_user_by_referral_code(raw_ref)
        if referrer and referrer["id"] != db_user["id"]:
            await db.set_user_referred_by(db_user["id"], referrer["id"])

    welcome = await db.get_setting("welcome_text", t("welcome"))
    await message.answer(welcome, reply_markup=main_menu(is_admin))


async def _cancel_dangling_payment(db_user: dict):
    """If the user picked card-to-card (for a top-up, a purchase, or a
    renewal) and then backed out — via /start, "🔙 بازگشت", or "❌ انصراف"
    — before ever sending a receipt photo, the payment record created for
    that attempt was previously left sitting in the DB as 'pending'
    forever: still showing up in the admin's pending-payments list with
    working ✅/❌ buttons, even though the user explicitly cancelled and
    nothing was actually paid. This finds that exact dangling payment (if
    any — most of the time there isn't one) and marks it cancelled so it
    stops showing up for admin review."""
    db = get_db()
    payment = await db.get_latest_unreceipted_pending_payment(db_user["id"])
    if payment:
        await db.cancel_payment_if_unreceipted(payment["id"])


@router.message(F.text == t("back"))
async def cmd_back(message: Message, is_admin: bool, state: FSMContext, db_user: dict):
    await state.clear()
    await _cancel_dangling_payment(db_user)
    await message.answer(t("main_menu"), reply_markup=main_menu(is_admin))


@router.message(F.text == t("cancel"))
async def cmd_cancel(message: Message, is_admin: bool, state: FSMContext, db_user: dict):
    await state.clear()
    await _cancel_dangling_payment(db_user)
    await message.answer(t("operation_cancelled"), reply_markup=main_menu(is_admin))


async def _send_buy_panel_list(answer, db_user: dict):
    """ابتدا لیست پنل‌های فعال رو نشون می‌ده تا کاربر یکی رو انتخاب کنه."""
    db = get_db()
    # فقط پنل‌هایی که حداقل یه محصول فعال دارن نشون بده
    panels_raw = await db.get_panels(active_only=True)
    products_all = await db.get_products(active_only=True, trial=False)

    panel_has_products = {p["panel_id"] for p in products_all}
    panels = [p for p in panels_raw if p["id"] in panel_has_products]

    if not panels:
        await answer(t("no_products"))
        return

    if len(panels) == 1:
        # فقط یه پنل داریم، مستقیم محصولاتش رو نشون بده
        panel = panels[0]
        prods = [p for p in products_all if p["panel_id"] == panel["id"]]
        await answer(
            f"🖥 {panel['name']}\n\n📦 یک پلن را انتخاب کنید:",
            reply_markup=products_by_panel_inline(prods, panel["name"]),
        )
        return

    await answer(
        "🖥 ابتدا یک پنل را انتخاب کنید:",
        reply_markup=panels_buy_inline(panels),
    )


@router.message(F.text == t("buy_service"))
async def buy_service(message: Message, db_user: dict):
    db = get_db()
    settings = get_settings()
    channel = await db.get_setting("channel_required") or settings.required_channel
    if channel and not await check_channel(message.bot.get_chat_member, message.from_user.id, channel):
        invite_link = await db.get_setting("channel_invite_link", "")
        await message.answer(
            t("channel_required"),
            reply_markup=channel_required_inline(invite_link, "recheck:buy"),
        )
        return

    await _send_buy_panel_list(message.answer, db_user)


@router.callback_query(F.data == "recheck:buy")
async def recheck_buy_channel(callback: CallbackQuery, db_user: dict):
    db = get_db()
    settings = get_settings()
    channel = await db.get_setting("channel_required") or settings.required_channel
    if channel and not await check_channel(callback.bot.get_chat_member, callback.from_user.id, channel):
        await callback.answer("❌ هنوز در کانال عضو نشده‌اید.", show_alert=True)
        return
    await callback.answer("✅ عضویت تأیید شد.")
    await _send_buy_panel_list(callback.message.answer, db_user)


@router.callback_query(F.data.startswith("buy_panel:"))
async def buy_panel_selected(callback: CallbackQuery):
    """کاربر یک پنل رو انتخاب کرد — محصولات اون پنل رو نشون بده."""
    panel_id = int(callback.data.split(":")[1])
    db = get_db()
    panel = await db.get_panel(panel_id)
    if not panel:
        await callback.answer("پنل پیدا نشد", show_alert=True)
        return

    products = await db.get_products(active_only=True, trial=False)
    panel_products = [p for p in products if p["panel_id"] == panel_id]

    if not panel_products:
        await callback.answer("❌ در این پنل محصول فعالی وجود ندارد.", show_alert=True)
        return

    await callback.message.edit_text(
        f"🖥 {panel['name']}\n\n📦 یک پلن را انتخاب کنید:",
        reply_markup=products_by_panel_inline(panel_products, panel["name"]),
    )
    await callback.answer()


@router.callback_query(F.data == "buy_back_panels")
async def buy_back_to_panels(callback: CallbackQuery):
    """برگشت به صفحه انتخاب پنل."""
    db = get_db()
    panels_raw = await db.get_panels(active_only=True)
    products_all = await db.get_products(active_only=True, trial=False)
    panel_has_products = {p["panel_id"] for p in products_all}
    panels = [p for p in panels_raw if p["id"] in panel_has_products]

    if not panels:
        await callback.answer(t("no_products"), show_alert=True)
        return

    await callback.message.edit_text(
        "🖥 ابتدا یک پنل را انتخاب کنید:",
        reply_markup=panels_buy_inline(panels),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("buy:"))
async def buy_product_preview(callback: CallbackQuery, state: FSMContext):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("محصول پیدا نشد", show_alert=True)
        return

    # کوپن احتمالی که کاربر قبلاً وارد کرده
    fsm_data = await state.get_data()
    coupon_code = fsm_data.get("coupon_code")
    discount_amount = fsm_data.get("discount_amount", 0)

    text, markup = _build_product_preview(product, coupon_code, discount_amount)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data.startswith("enter_coupon:"))
async def enter_coupon_start(callback: CallbackQuery, state: FSMContext):
    product_id = int(callback.data.split(":")[1])
    await state.update_data(coupon_product_id=product_id)
    await state.set_state(CouponForm.code)
    await callback.message.answer(
        "🎟 کد کوپن تخفیف خود را وارد کنید:",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(CouponForm.code)
async def enter_coupon_code(message: Message, state: FSMContext, db_user: dict):
    if message.text == t("cancel"):
        await state.set_state(None)
        await state.update_data(coupon_code=None, discount_amount=0, coupon_id=None)
        data = await state.get_data()
        product_id = data.get("coupon_product_id")
        await message.answer(t("operation_cancelled"))
        if product_id:
            db = get_db()
            product = await db.get_product(product_id)
            if product:
                await message.answer(
                    f"📦 {product['name']}\n💰 قیمت: {product['price']:,} تومان",
                    reply_markup=confirm_buy_inline(product_id, product.get("panel_id")),
                )
        return

    code = (message.text or "").strip()
    db = get_db()
    coupon, err = await db.validate_coupon(code, db_user["id"])
    if err:
        await message.answer(err)
        await state.set_state(None)
        data = await state.get_data()
        product_id = data.get("coupon_product_id")
        if product_id:
            product = await db.get_product(product_id)
            if product:
                await message.answer(
                    f"📦 {product['name']}\n💰 قیمت: {product['price']:,} تومان",
                    reply_markup=confirm_buy_inline(product_id, product.get("panel_id")),
                )
        return

    data = await state.get_data()
    product_id = data.get("coupon_product_id")
    product = await db.get_product(product_id) if product_id else None
    if not product:
        await message.answer("❌ محصول پیدا نشد.")
        await state.clear()
        return

    discount = db.calc_discount(coupon, product["price"])
    final_price = product["price"] - discount

    await state.set_state(None)
    await state.update_data(
        coupon_code=coupon["code"],
        coupon_id=coupon["id"],
        discount_amount=discount,
    )

    text = (
        f"✅ کوپن «{coupon['code']}» اعمال شد!\n\n"
        f"📦 {product['name']}\n"
        f"📊 حجم: {product['volume_gb']} GB\n"
        f"⏱ مدت: {product['duration_days']} روز\n"
        f"💰 قیمت اصلی: {product['price']:,} تومان\n"
        f"🎟 تخفیف: −{discount:,} تومان\n"
        f"💵 قیمت نهایی: {final_price:,} تومان\n"
        f"📡 پنل: {product['panel_name']}\n"
    )
    await message.answer(
        text,
        reply_markup=confirm_buy_inline(
            product_id,
            product.get("panel_id"),
            coupon_code=coupon["code"],
            discount_amount=discount,
        ),
    )


@router.callback_query(F.data.startswith("confirm_buy:"))
async def confirm_buy(callback: CallbackQuery, db_user: dict, state: FSMContext):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("محصول پیدا نشد", show_alert=True)
        return

    async with _get_user_lock(db_user["id"]):
        # کوپن از FSM state
        fsm_data = await state.get_data()
        coupon_code = fsm_data.get("coupon_code")
        coupon_id = fsm_data.get("coupon_id")

        consumed_coupon = False
        discount_amount = 0
        if coupon_id:
            c_ok, discount_val, c_err = await db.consume_coupon_atomic(coupon_id, db_user["id"], product["price"])
            if not c_ok:
                await callback.answer(c_err or "کوپن نامعتبر است", show_alert=True)
                await state.update_data(coupon_code=None, coupon_id=None, discount_amount=0)
                return
            discount_amount = discount_val
            consumed_coupon = True

        final_price = max(0, product["price"] - discount_amount)

        # کسر اتمیک موجودی پیش از ایجاد سرویس روی پنل (جلوگیری از Race Condition)
        deducted = await db.deduct_balance_atomic(db_user["id"], final_price)
        if not deducted:
            if consumed_coupon and coupon_id:
                await db.rollback_coupon_use(coupon_id, db_user["id"])
            fresh_user = await db._fetchone("SELECT balance FROM users WHERE id = ?", (db_user["id"],))
            current_balance = fresh_user["balance"] if fresh_user else 0
            deficit = max(0, final_price - current_balance)
            mode = await _get_payment_mode(db)
            if mode == "none":
                text = (
                    f"❌ موجودی کیف پول کافی نیست.\n\n"
                    f"موجودی شما: {current_balance:,} تومان\n"
                    f"مبلغ مورد نیاز: {final_price:,} تومان\n"
                    f"کسری موجودی: {deficit:,} تومان\n\n"
                    f"⚠️ در حال حاضر تمامی روش‌های پرداخت موقتاً غیرفعال هستند. لطفاً با پشتیبانی در ارتباط باشید."
                )
                await callback.message.edit_text(text, reply_markup=cancel_kb())
            else:
                await callback.message.edit_text(
                    t(
                        "insufficient_balance",
                        balance=current_balance,
                        price=final_price,
                        deficit=deficit,
                    ),
                    reply_markup=insufficient_balance_inline(product_id, mode=mode),
                )
            await callback.answer()
            return

        try:
            result = await sub_service.create_from_product(
                db_user["id"],
                callback.from_user.id,
                product,
            )
        except Exception as e:
            logger.exception("Purchase failed during panel client creation")
            # عودت اتمیک موجودی و کوپن در صورت شکست ساخت کلاینت روی پنل
            await db.refund_balance(db_user["id"], final_price)
            if consumed_coupon and coupon_id:
                await db.rollback_coupon_use(coupon_id, db_user["id"])
            await callback.message.edit_text(f"❌ خطا در ساخت سرویس روی پنل: {e}")
            await callback.answer()
            return

        order_id, _order_code = await db.create_order(
            db_user["id"],
            product_id,
            final_price,
            "balance",
            f"خرید {product['name']}"
            + (f" (کوپن: {coupon_code}، تخفیف: {discount_amount:,} تومان)" if coupon_code else ""),
        )
        await _reward_referral_and_notify(
            callback.bot, db, db_user["id"], final_price, order_id, f"خرید {product['name']}"
        )
        await state.update_data(coupon_code=None, coupon_id=None, discount_amount=0)

        success_text = t(
            "purchase_success",
            email=result["email"],
            volume=product["volume_gb"],
            days=product["duration_days"],
        )
        if coupon_code and discount_amount:
            success_text += f"\n\n🎟 کوپن «{coupon_code}» اعمال شد — {discount_amount:,} تومان تخفیف"

        await callback.message.edit_text(
            success_text,
            parse_mode="Markdown",
            reply_markup=service_actions_inline(result["id"], show_back=False),
        )
        await callback.answer()


@router.callback_query(F.data.startswith("card_topup:"))
async def card_topup_start(callback: CallbackQuery, db_user: dict, state: FSMContext):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("محصول پیدا نشد", show_alert=True)
        return

    # کوپن احتمالی
    fsm_data = await state.get_data()
    coupon_code = fsm_data.get("coupon_code")
    coupon_id = fsm_data.get("coupon_id")
    discount_amount = int(fsm_data.get("discount_amount", 0))
    final_price = max(0, product["price"] - discount_amount)

    fresh_user = await db._fetchone("SELECT * FROM users WHERE id = ?", (db_user["id"],))
    balance = fresh_user["balance"] if fresh_user else db_user["balance"]
    deficit = final_price - balance
    if deficit <= 0:
        await callback.answer("موجودی شما کافی است، دوباره روی تأیید خرید بزنید.", show_alert=True)
        return

    card_enabled = (await db.get_setting("card_payment_enabled", "1")) == "1"
    if not card_enabled:
        await callback.answer("❌ پرداخت کارت به کارت دستی در حال حاضر غیرفعال است.", show_alert=True)
        return

    settings = get_settings()
    card = (await db.get_setting("card_number", "")).strip() or (settings.card_number or "").strip()
    if not card:
        await callback.answer("❌ شماره کارت هنوز توسط مدیریت ثبت نشده است. لطفاً از طریق پشتیبانی اقدام فرمایید.", show_alert=True)
        return

    payment_id = await _send_card_payment_instructions(
        callback.message.answer, db, db_user["id"], deficit, product_id=product_id,
    )
    if coupon_code and discount_amount:
        await db._execute(
            "UPDATE payments SET coupon_code = ?, discount_amount = ? WHERE id = ?",
            (coupon_code, discount_amount, payment_id),
        )

    await callback.answer()


@router.callback_query(F.data.startswith("cg_buy:"))
async def cardgozar_buy_start(callback: CallbackQuery, db_user: dict, state: FSMContext):
    product_id = int(callback.data.split(":")[1])
    db = get_db()
    product = await db.get_product(product_id)
    if not product:
        await callback.answer("محصول پیدا نشد", show_alert=True)
        return

    fsm_data = await state.get_data()
    coupon_code = fsm_data.get("coupon_code")
    discount_amount = int(fsm_data.get("discount_amount", 0))
    final_price = max(0, product["price"] - discount_amount)

    fresh_user = await db._fetchone("SELECT * FROM users WHERE id = ?", (db_user["id"],))
    balance = fresh_user["balance"] if fresh_user else db_user["balance"]
    deficit = final_price - balance
    if deficit <= 0:
        await callback.answer("موجودی شما کافی است، روی دکمه تأیید خرید بزنید.", show_alert=True)
        return

    await callback.answer("⏳ در حال ایجاد فاکتور درگاه کارت‌گذر...")
    await _initiate_cardgozar_payment(
        callback.message.answer,
        db,
        db_user["id"],
        deficit,
        product_id=product_id,
        coupon_code=coupon_code,
        discount_amount=discount_amount,
    )


@router.callback_query(F.data == "cancel")
async def callback_cancel(callback: CallbackQuery):
    await callback.message.edit_text(t("operation_cancelled"))
    await callback.answer()


async def _resolve_trial_product(db) -> dict | None:
    """Build the product-like dict used to provision a trial account.

    Prefers a dedicated trial product (is_trial=1) if one exists, applying any
    admin-configured volume/duration overrides on top of it. Falls back to a
    fully settings-driven trial (trial_panel_id/trial_volume_gb/trial_duration_days)
    so admins can configure trials without needing to create a product at all.
    """
    vol_override = await db.get_setting("trial_volume_gb", "")
    days_override = await db.get_setting("trial_duration_days", "")

    trial_product_id = int(await db.get_setting("trial_product_id", "0") or 0)
    product = None
    if trial_product_id:
        product = await db.get_product(trial_product_id)
    if not product:
        products = await db.get_products(active_only=True, trial=True)
        if products:
            product = products[0]

    if product:
        product = dict(product)
        if vol_override:
            product["volume_gb"] = float(vol_override)
        if days_override:
            product["duration_days"] = int(days_override)
        return product

    panel_id_setting = await db.get_setting("trial_panel_id", "")
    if not panel_id_setting:
        return None
    panel = await db.get_panel(int(panel_id_setting))
    if not panel:
        return None
    return {
        "id": None,
        "panel_id": panel["id"],
        "volume_gb": float(vol_override) if vol_override else 1.0,
        "duration_days": int(days_override) if days_override else 1,
        "name": "اکانت تست",
        "price": 0,
        "is_trial": 1,
    }


@router.message(F.text == t("trial"))
async def trial_account(message: Message, db_user: dict):
    db = get_db()
    async with _get_user_lock(db_user["id"]):
        if await db.user_has_trial(db_user["id"]):
            await message.answer(t("trial_used"))
            return

        trial_enabled = await db.get_setting("trial_enabled", "1")
        if trial_enabled != "1":
            await message.answer(t("trial_disabled"))
            return

        product = await _resolve_trial_product(db)
        if not product:
            await message.answer(t("trial_disabled"))
            return

        try:
            result = await sub_service.create_from_product(
                db_user["id"],
                message.from_user.id,
                product,
                is_trial=True,
            )

            trial_apps = await db.get_trial_apps()

            await message.answer(
                t(
                    "trial_success",
                    email=result["email"],
                    volume=product["volume_gb"],
                    days=product["duration_days"],
                ),
                parse_mode="Markdown",
                reply_markup=service_actions_inline(
                    result["id"], show_back=False, renewable=False, trial_apps=trial_apps,
                ),
            )

            extra_message = await db.get_setting("trial_extra_message", "")
            if extra_message:
                await message.answer(extra_message)
        except ValueError as e:
            await message.answer(str(e))
        except Exception as e:
            logger.exception("Trial failed")
            await message.answer(f"❌ خطا: {html.escape(str(e))}")


@router.callback_query(F.data.startswith("dl_trial_apk:"))
async def send_trial_apk(callback: CallbackQuery):
    app_id = int(callback.data.split(":")[1])
    db = get_db()
    app = await db.get_trial_app(app_id)
    if not app:
        await callback.answer("❌ این فایل دیگر موجود نیست.", show_alert=True)
        return
    try:
        await callback.message.answer_document(
            app["file_id"], caption=app["caption"] or None,
        )
    except Exception:
        logger.exception("Failed to send trial app file")
        await callback.answer("❌ خطا در ارسال فایل. با پشتیبانی تماس بگیرید.", show_alert=True)
        return
    await callback.answer()


@router.message(F.text == t("my_services"))
async def my_services(message: Message, db_user: dict):
    db = get_db()
    services = await db.get_user_subscriptions(db_user["id"])
    active = [s for s in services if s["status"] == "active"]
    if not active:
        await message.answer(t("no_services"))
        return
    await message.answer("📦 سرویس‌های شما:", reply_markup=services_inline(active))


@router.callback_query(F.data == "back_services")
async def back_services(callback: CallbackQuery, db_user: dict):
    db = get_db()
    services = await db.get_user_subscriptions(db_user["id"])
    active = [s for s in services if s["status"] == "active"]
    await callback.message.edit_text(
        "📦 سرویس‌های شما:",
        reply_markup=services_inline(active),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("service:"))
async def service_detail(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return

    try:
        usage = await sub_service.get_usage(sub_id)
        used = usage["used_gb"]
        expiry = format_expiry(usage["expiry_time"])
    except Exception:
        used = "—"
        expiry = format_expiry(sub.get("expiry_time", 0))

    text = t(
        "service_detail",
        id=sub["id"],
        email=sub["email"],
        volume=sub["volume_gb"],
        used=used,
        expiry=expiry,
        panel=sub.get("panel_name", ""),
    )
    await callback.message.edit_text(
        text,
        parse_mode="Markdown",
        reply_markup=service_actions_inline(
            sub_id,
            renewable=not sub.get("is_trial") and bool(sub.get("product_id")),
            auto_renew=bool(sub.get("auto_renew")),
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("svc_autorenew:"))
async def toggle_auto_renew(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return
    if sub.get("is_trial") or not sub.get("product_id"):
        await callback.answer("❌ تمدید خودکار برای این سرویس در دسترس نیست.", show_alert=True)
        return

    new_state = not bool(sub.get("auto_renew"))
    await db.set_subscription_auto_renew(sub_id, new_state)
    sub = await db.get_subscription(sub_id)

    try:
        usage = await sub_service.get_usage(sub_id)
        used = usage["used_gb"]
        expiry = format_expiry(usage["expiry_time"])
    except Exception:
        used = "—"
        expiry = format_expiry(sub.get("expiry_time", 0))

    text = t(
        "service_detail",
        id=sub["id"],
        email=sub["email"],
        volume=sub["volume_gb"],
        used=used,
        expiry=expiry,
        panel=sub.get("panel_name", ""),
    )
    await callback.message.edit_text(
        text,
        parse_mode="Markdown",
        reply_markup=service_actions_inline(
            sub_id,
            renewable=not sub.get("is_trial") and bool(sub.get("product_id")),
            auto_renew=new_state,
        ),
    )
    if new_state:
        await callback.answer(
            "🟢 تمدید خودکار روشن شد. اگر موجودی کیف پولتان کافی باشد، سرویس در زمان انقضا خودکار تمدید می‌شود.",
            show_alert=True,
        )
    else:
        await callback.answer("⚪️ تمدید خودکار خاموش شد.")


@router.callback_query(F.data.startswith("getconfig:"))
async def get_config(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return

    links = load_config_links(sub)
    if not links:
        await callback.answer("❌ کانفیگی برای این سرویس ثبت نشده است.", show_alert=True)
        return

    for i, link in enumerate(links, 1):
        label = f"🔧 کانفیگ {i} از {len(links)}" if len(links) > 1 else "🔧 کانفیگ شما"
        await callback.message.answer(f"{label}:\n`{link}`", parse_mode="Markdown")
    await callback.answer()


@router.callback_query(F.data.startswith("getsublink:"))
async def get_sub_link(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return

    sub_link = sub.get("sub_link")
    if not sub_link:
        await callback.answer("❌ لینک ساب برای این سرویس ثبت نشده است.", show_alert=True)
        return

    await callback.message.answer(f"🔗 لینک سابسکریپشن:\n`{sub_link}`", parse_mode="Markdown")
    await callback.answer()


@router.callback_query(F.data.startswith("refresh:"))
async def refresh_link(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return

    try:
        await sub_service.refresh_links(sub_id)
        await callback.message.answer(
            "🔄 کانفیگ‌ها و لینک ساب بروزرسانی شد. برای دریافت نسخه جدید از دکمه‌های "
            "«دریافت کانفیگ» یا «دریافت لینک ساب» استفاده کنید."
        )
    except Exception as e:
        await callback.message.answer(f"❌ خطا: {html.escape(str(e))}")
    await callback.answer()


@router.callback_query(F.data.startswith("svc_renew:"))
async def renew_service_confirm(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return
    if sub.get("is_trial"):
        await callback.answer("❌ سرویس‌های تستی قابل تمدید نیستند.", show_alert=True)
        return
    if not sub.get("product_id"):
        await callback.answer("❌ این سرویس به محصولی متصل نیست و قابل تمدید نیست.", show_alert=True)
        return
    product = await db.get_product(sub["product_id"])
    if not product:
        await callback.answer("❌ محصول مرتبط با این سرویس دیگر موجود نیست.", show_alert=True)
        return

    text = (
        f"🔁 تمدید سرویس «{sub['email']}»\n"
        f"📊 حجم اضافه: {product['volume_gb']} GB\n"
        f"⏱ مدت اضافه: {product['duration_days']} روز\n"
        f"💰 هزینه: {product['price']:,} تومان\n\n"
        "آیا تأیید می‌کنید؟"
    )
    await callback.message.answer(text, reply_markup=renew_confirm_inline(sub_id))
    await callback.answer()


@router.callback_query(F.data.startswith("svc_renew_ok:"))
async def renew_service_execute(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return
    product = await db.get_product(sub["product_id"]) if sub.get("product_id") else None
    if not product:
        await callback.answer("❌ این سرویس قابل تمدید نیست.", show_alert=True)
        return

    price = product["price"]

    async with _get_user_lock(db_user["id"]):
        # کسر اتمیک پیش از درخواست به پنل (جلوگیری از Race Condition)
        deducted = await db.deduct_balance_atomic(db_user["id"], price)
        if not deducted:
            fresh_user = await db._fetchone("SELECT balance FROM users WHERE id = ?", (db_user["id"],))
            current_balance = fresh_user["balance"] if fresh_user else 0
            deficit = max(0, price - current_balance)
            mode = await _get_payment_mode(db)
            if mode == "none":
                text = (
                    f"❌ موجودی کیف پول کافی نیست.\n\n"
                    f"موجودی شما: {current_balance:,} تومان\n"
                    f"مبلغ مورد نیاز: {price:,} تومان\n"
                    f"کسری موجودی: {deficit:,} تومان\n\n"
                    f"⚠️ در حال حاضر تمامی روش‌های پرداخت موقتاً غیرفعال هستند. لطفاً با پشتیبانی در ارتباط باشید."
                )
                await callback.message.edit_text(text, reply_markup=cancel_kb())
            else:
                await callback.message.edit_text(
                    t("insufficient_balance", balance=current_balance, price=price, deficit=deficit),
                    reply_markup=insufficient_balance_renew_inline(sub_id, mode=mode),
                )
            await callback.answer()
            return

        try:
            result = await sub_service.renew_subscription(
                sub_id, product["duration_days"], product["volume_gb"]
            )
        except Exception as e:
            logger.exception("Renew failed on panel")
            # عودت وجه در صورت شکست تمدید در پنل
            await db.refund_balance(db_user["id"], price)
            await callback.message.edit_text(f"❌ خطا در تمدید: {e}")
            await callback.answer()
            return

        order_id, _order_code = await db.create_order(
            db_user["id"],
            product["id"],
            price,
            "balance",
            f"تمدید {product['name']} (سرویس #{sub_id})",
        )
        await _reward_referral_and_notify(
            callback.bot, db, db_user["id"], price, order_id, f"تمدید {product['name']}"
        )
        await callback.message.edit_text(
            f"✅ سرویس با موفقیت تمدید شد!\n\n"
            f"📊 حجم فعلی: {result['volume_gb']} GB\n"
            f"⏱ انقضای جدید: {format_expiry(result['expiry_time'])}",
            reply_markup=service_actions_inline(sub_id, show_back=False),
        )
        await callback.answer()


@router.callback_query(F.data.startswith("card_topup_renew:"))
async def card_topup_renew_start(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return
    product = await db.get_product(sub["product_id"]) if sub.get("product_id") else None
    if not product:
        await callback.answer("❌ این سرویس قابل تمدید نیست.", show_alert=True)
        return

    fresh_user = await db._fetchone("SELECT * FROM users WHERE id = ?", (db_user["id"],))
    balance = fresh_user["balance"] if fresh_user else db_user["balance"]
    deficit = product["price"] - balance
    if deficit <= 0:
        await callback.answer("موجودی شما کافی است، دوباره روی تأیید تمدید بزنید.", show_alert=True)
        return

    card_enabled = (await db.get_setting("card_payment_enabled", "1")) == "1"
    if not card_enabled:
        await callback.answer("❌ پرداخت کارت به کارت دستی در حال حاضر غیرفعال است.", show_alert=True)
        return

    settings = get_settings()
    card = (await db.get_setting("card_number", "")).strip() or (settings.card_number or "").strip()
    if not card:
        await callback.answer("❌ شماره کارت هنوز توسط مدیریت ثبت نشده است. لطفاً از طریق پشتیبانی اقدام فرمایید.", show_alert=True)
        return

    await _send_card_payment_instructions(
        callback.message.answer, db, db_user["id"], deficit, renew_sub_id=sub_id,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("cg_renew:"))
async def cardgozar_renew_start(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return
    product = await db.get_product(sub["product_id"]) if sub.get("product_id") else None
    if not product:
        await callback.answer("❌ این سرویس قابل تمدید نیست.", show_alert=True)
        return

    fresh_user = await db._fetchone("SELECT * FROM users WHERE id = ?", (db_user["id"],))
    balance = fresh_user["balance"] if fresh_user else db_user["balance"]
    deficit = product["price"] - balance
    if deficit <= 0:
        await callback.answer("موجودی شما کافی است، دوباره روی تأیید تمدید بزنید.", show_alert=True)
        return

    await callback.answer("⏳ در حال ایجاد فاکتور درگاه کارت‌گذر...")
    await _initiate_cardgozar_payment(
        callback.message.answer,
        db,
        db_user["id"],
        deficit,
        renew_sub_id=sub_id,
    )


@router.callback_query(F.data.startswith("usage:"))
async def show_usage(callback: CallbackQuery, db_user: dict):
    sub_id = int(callback.data.split(":")[1])
    db = get_db()
    sub = await db.get_subscription(sub_id)
    if not sub or sub["user_id"] != db_user["id"]:
        await callback.answer("سرویس پیدا نشد", show_alert=True)
        return

    try:
        usage = await sub_service.get_usage(sub_id)
        text = (
            f"📊 مصرف سرویس #{sub_id}\n"
            f"⬆️ آپلود: {usage['used_gb']:.2f} GB (از {usage['total_gb']} GB)\n"
            f"⏱ انقضا: {format_expiry(usage['expiry_time'])}"
        )
        await callback.message.answer(text)
    except Exception as e:
        await callback.message.answer(f"❌ خطا: {html.escape(str(e))}")
    await callback.answer()


@router.message(F.text == t("balance"))
async def show_balance(message: Message, db_user: dict):
    await message.answer(
        t("balance_info", balance=db_user["balance"]),
        reply_markup=balance_inline(),
    )


async def _start_deposit_flow(answer, state: FSMContext):
    db = get_db()
    min_dep = int(await db.get_setting("min_deposit", "10000"))
    await state.set_state(DepositForm.amount)
    await answer(t("enter_deposit_amount", min=min_dep), reply_markup=cancel_kb())


@router.message(F.text == t("deposit"))
async def deposit_start(message: Message, state: FSMContext):
    await _start_deposit_flow(message.answer, state)


@router.callback_query(F.data == "deposit_start_cb")
async def deposit_start_callback(callback: CallbackQuery, state: FSMContext):
    await _start_deposit_flow(callback.message.answer, state)
    await callback.answer()


@router.message(DepositForm.amount)
async def deposit_amount(message: Message, state: FSMContext, db_user: dict):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=main_menu())
        return

    db = get_db()
    min_dep = int(await db.get_setting("min_deposit", "10000"))
    amount = parse_positive_int(message.text or "")
    if not amount or amount < min_dep:
        await message.answer(t("invalid_amount"))
        return

    mode = await _get_payment_mode(db)

    if mode == "both":
        await state.clear()
        await message.answer(
            f"💰 مبلغ درخواستی برای افزایش موجودی: <b>{amount:,} تومان</b>\n\n"
            "لطفاً روش پرداخت دلخواه خود را انتخاب کنید:",
            reply_markup=payment_method_choice_inline("deposit", 0, amount),
            parse_mode="HTML",
        )
    elif mode == "cardgozar":
        await state.clear()
        await _initiate_cardgozar_payment(message.answer, db, db_user["id"], amount)
    elif mode == "card":
        settings = get_settings()
        card = (await db.get_setting("card_number", "")).strip() or (settings.card_number or "").strip()
        if not card:
            await message.answer("❌ شماره کارت هنوز توسط مدیریت ثبت نشده است. لطفاً از طریق پشتیبانی اقدام فرمایید.")
            await state.clear()
            return

        await state.clear()
        await _send_card_payment_instructions(message.answer, db, db_user["id"], amount)
    else:  # mode == "none"
        await state.clear()
        await message.answer(
            "❌ در حال حاضر تمامی روش‌های پرداخت توسط مدیریت موقتاً غیرفعال شده‌اند.\n"
            "لطفاً ساعاتی دیگر مجدداً تلاش کرده یا با پشتیبانی در ارتباط باشید.",
            reply_markup=main_menu(),
        )


async def _process_receipt_upload(
    message: Message,
    db,
    db_user: dict,
    payment: dict,
    file_id: str,
    *,
    is_doc: bool = False,
    invoice_chat_id: int | None = None,
    invoice_message_id: int | None = None,
):
    payment_id = payment["id"]
    await db._execute(
        "UPDATE payments SET receipt_file_id = ? WHERE id = ?",
        (file_id, payment_id),
    )

    is_cg = payment.get("payment_method") == "cardgozar" or bool(payment.get("gateway_payment_url"))

    user_name = html.escape(message.from_user.full_name or "—")
    username_str = f"@{message.from_user.username}" if message.from_user.username else "ندارد"

    if is_cg:
        header = "🧾 <b>رسید دستی درگاه کارت‌گذر (عدم تایید خودکار)</b>"
    else:
        header = "💳 <b>درخواست افزایش موجودی (کارت به کارت)</b>"

    caption_lines = [
        header,
        "",
        f"▫️ شماره پرداخت: <b>#{payment_id}</b>",
        f"👤 کاربر: <b>{user_name}</b> ({username_str})",
        f"🆔 چت‌آیدی: <code>{message.from_user.id}</code>",
        f"💰 مبلغ پرداختی: <b>{payment['amount']:,} تومان</b>",
    ]

    if is_cg:
        if payment.get("gateway_tracking_code"):
            caption_lines.append(f"🔢 شناسه/کد رهگیری: <code>{payment['gateway_tracking_code']}</code>")
        if payment.get("gateway_payment_url"):
            caption_lines.append(f"🔗 لینک درگاه: {payment['gateway_payment_url']}")

    if payment.get("coupon_code") and payment.get("discount_amount"):
        original = payment["amount"] + payment["discount_amount"]
        caption_lines.extend([
            f"🎟 کوپن تخفیف: <code>{payment['coupon_code']}</code>",
            f"📉 مقدار تخفیف: −{payment['discount_amount']:,} تومان",
            f"🏷 قیمت اصلی: {original:,} تومان",
        ])

    if payment.get("renew_sub_id"):
        caption_lines.append(f"🔁 برای تکمیل تمدید سرویس: #{payment['renew_sub_id']}")
    elif payment.get("reseller_plan_id"):
        plan = await db.get_reseller_plan(payment["reseller_plan_id"])
        if plan:
            caption_lines.append(f"🤝 برای تکمیل خرید/تمدید نمایندگی: {plan['name']}")
    elif payment.get("product_id"):
        product = await db.get_product(payment["product_id"])
        if product:
            caption_lines.append(f"🛒 برای تکمیل خرید: {product['name']}")

    caption = "\n".join(caption_lines)

    settings = get_settings()
    sent_refs = []
    reply_kb = payment_actions_inline(
        payment_id,
        gateway_url=payment.get("gateway_payment_url") if is_cg else None,
    )

    for admin_id in settings.admin_ids:
        try:
            if is_doc:
                sent = await message.bot.send_document(
                    admin_id,
                    file_id,
                    caption=caption,
                    reply_markup=reply_kb,
                    parse_mode="HTML",
                )
            else:
                sent = await message.bot.send_photo(
                    admin_id,
                    file_id,
                    caption=caption,
                    reply_markup=reply_kb,
                    parse_mode="HTML",
                )
            sent_refs.append({"chat_id": sent.chat.id, "message_id": sent.message_id})
        except Exception as exc:
            logger.warning("Failed sending receipt to admin %s: %s", admin_id, exc)

    if sent_refs:
        await db.set_payment_notif_chats(payment_id, sent_refs)

    if invoice_chat_id and invoice_message_id and is_cg:
        try:
            await message.bot.edit_message_reply_markup(
                chat_id=invoice_chat_id,
                message_id=invoice_message_id,
                reply_markup=cardgozar_receipt_submitted_inline(payment_id),
            )
        except Exception as exc:
            logger.debug("Failed updating invoice keyboard after receipt upload: %s", exc)

    await message.answer(
        "✅ رسید شما با موفقیت برای مدیریت ارسال شد.\n"
        "به محض بررسی و تأیید رسید توسط ادمین، حسابتان شارژ و نتیجه به شما اطلاع داده خواهد شد.",
        reply_markup=main_menu(),
    )


@router.message(ManualReceiptForm.waiting_for_receipt)
async def manual_receipt_handler(message: Message, state: FSMContext, db_user: dict):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=main_menu())
        return

    file_id = None
    is_doc = False
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document:
        mime = (message.document.mime_type or "").lower()
        if mime.startswith("image/"):
            file_id = message.document.file_id
            is_doc = True
        else:
            await message.answer("⚠️ لطفاً فایل تصویر رسید (عکس) را ارسال فرمایید.")
            return
    else:
        await message.answer(
            "📸 لطفاً تصویر رسید پرداخت خود را ارسال کنید، یا دکمه «❌ انصراف» را لمس نمایید.",
            reply_markup=cancel_kb(),
        )
        return

    data = await state.get_data()
    payment_id = data.get("manual_receipt_payment_id")
    inv_chat_id = data.get("invoice_chat_id")
    inv_msg_id = data.get("invoice_message_id")
    await state.clear()

    db = get_db()
    payment = None
    if payment_id:
        payment = await db.get_payment(payment_id)
        if payment and (payment["user_id"] != db_user["id"] or payment["status"] != "pending"):
            payment = None

    if not payment:
        pending = await db._fetchall(
            "SELECT * FROM payments WHERE user_id = ? AND status = 'pending' AND receipt_file_id IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (db_user["id"],),
        )
        if pending:
            payment = pending[0]

    if not payment:
        await message.answer("❌ هیچ فاکتور پرداخت فعالی برای ثبت رسید یافت نشد.", reply_markup=main_menu())
        return

    await _process_receipt_upload(message, db, db_user, payment, file_id, is_doc=is_doc, invoice_chat_id=inv_chat_id, invoice_message_id=inv_msg_id)


@router.message(F.photo)
async def deposit_receipt(message: Message, db_user: dict, state: FSMContext):
    file_id = message.photo[-1].file_id
    await _handle_generic_receipt(message, db_user, state, file_id, is_doc=False)


@router.message(F.document)
async def deposit_receipt_doc(message: Message, db_user: dict, state: FSMContext):
    mime = (message.document.mime_type or "").lower()
    if not mime.startswith("image/"):
        return
    file_id = message.document.file_id
    await _handle_generic_receipt(message, db_user, state, file_id, is_doc=True)


async def _handle_generic_receipt(message: Message, db_user: dict, state: FSMContext, file_id: str, is_doc: bool):
    data = await state.get_data()
    payment_id = data.get("manual_receipt_payment_id")
    inv_chat_id = data.get("invoice_chat_id")
    inv_msg_id = data.get("invoice_message_id")
    await state.clear()

    db = get_db()
    payment = None
    if payment_id:
        payment = await db.get_payment(payment_id)
        if payment and (payment["user_id"] != db_user["id"] or payment["status"] != "pending"):
            payment = None

    if not payment:
        pending = await db._fetchall(
            "SELECT * FROM payments WHERE user_id = ? AND status = 'pending' AND receipt_file_id IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (db_user["id"],),
        )
        if not pending:
            return
        payment = pending[0]

    await _process_receipt_upload(message, db, db_user, payment, file_id, is_doc=is_doc, invoice_chat_id=inv_chat_id, invoice_message_id=inv_msg_id)


def _format_reseller_expiry(ts: int) -> str:
    if not ts:
        return "نامحدود"
    if ts < int(time.time()):
        return "منقضی شده"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _reseller_panel_url() -> str:
    panel_url = (get_settings().panel_url or "").strip()
    if not panel_url.startswith("https://"):
        return ""
    return panel_url.rstrip("/") + "/reseller/"


async def _send_reseller_plans(answer):
    db = get_db()
    plans = await db.get_reseller_plans(active_only=True)
    if not plans:
        await answer("❌ در حال حاضر پلن نمایندگی‌ای تعریف نشده است.")
        return
    await answer(
        "🤝 پلن‌های نمایندگی موجود:\nیک پلن را انتخاب کنید:",
        reply_markup=reseller_plans_inline(plans),
    )


@router.message(F.text == t("reseller_panel"))
async def reseller_panel_entry(message: Message, db_user: dict):
    db = get_db()
    reseller = await db.get_reseller_by_user(db_user["id"])
    if not reseller:
        await message.answer(
            "🤝 پنل نمایندگی\n\n"
            "با خرید یکی از پلن‌های نمایندگی، حجم و زمان مشخصی در اختیار شما قرار می‌گیرد. "
            "می‌توانید از طریق پنل تحت وب (Mini App) در همان سقف حجم/زمان، به دلخواه خودتان "
            "کانفیگ بسازید، آن‌ها را مدیریت (تمدید، تغییر حجم، غیرفعال‌سازی موقت یا حذف) کنید."
        )
        await _send_reseller_plans(message.answer)
        return

    now = int(time.time())
    expired = bool(reseller["expires_at"]) and reseller["expires_at"] < now
    disabled = reseller["status"] != "active"
    used = await db.get_reseller_used_gb(reseller["id"])
    remaining = max(0.0, reseller["quota_gb"] - used)

    status_text = (
        f"🤝 پنل نمایندگی شما\n\n"
        f"📦 پلن: {reseller.get('plan_name') or '—'}\n"
        f"📊 حجم کل: {reseller['quota_gb']} GB\n"
        f"📈 حجم تخصیص‌یافته به کانفیگ‌ها: {used:.2f} GB\n"
        f"📉 حجم باقیمانده: {remaining:.2f} GB\n"
        f"⏱ انقضا: {_format_reseller_expiry(reseller['expires_at'])}\n"
        f"وضعیت: "
    )
    if disabled:
        status_text += "🚫 غیرفعال‌شده توسط ادمین\n\n⚠️ برای اطلاعات بیشتر با پشتیبانی تماس بگیرید."
    elif expired:
        status_text += "⛔️ منقضی شده\n\n⚠️ مهلت پلن نمایندگی شما تمام شده و پنل تحت وب قفل شده. برای ادامه، پلن را تمدید کنید."
    else:
        status_text += "✅ فعال"

    await message.answer(
        status_text,
        reply_markup=reseller_status_inline(_reseller_panel_url(), expired or disabled),
    )


@router.callback_query(F.data == "res_renew_start")
async def reseller_renew_start(callback: CallbackQuery):
    await _send_reseller_plans(callback.message.answer)
    await callback.answer()


@router.callback_query(F.data == "res_back_plans")
async def reseller_back_to_plans(callback: CallbackQuery):
    db = get_db()
    plans = await db.get_reseller_plans(active_only=True)
    if not plans:
        await callback.answer("❌ پلنی وجود ندارد", show_alert=True)
        return
    await callback.message.edit_text(
        "🤝 پلن‌های نمایندگی موجود:\nیک پلن را انتخاب کنید:",
        reply_markup=reseller_plans_inline(plans),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("res_plan:"))
async def reseller_plan_preview(callback: CallbackQuery, db_user: dict):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پلن پیدا نشد", show_alert=True)
        return

    reseller = await db.get_reseller_by_user(db_user["id"])
    renew = bool(reseller)

    text = (
        f"🤝 {plan['name']}\n"
        f"📊 حجم: {plan['volume_gb']} GB\n"
        f"⏱ مدت: {plan['duration_days']} روز\n"
        f"💰 قیمت: {plan['price']:,} تومان\n"
        f"📡 پنل: {plan['panel_name']}\n"
    )
    if plan.get("description"):
        text += f"\n📝 {plan['description']}"
    if renew:
        text += (
            "\n\n⚠️ توجه: با تأیید این پلن، حجم و زمان پنل نمایندگی فعلی شما با این پلن "
            "جایگزین می‌شود (جمع نمی‌شود)."
        )
    await callback.message.edit_text(text, reply_markup=reseller_confirm_inline(plan_id, renew=renew))
    await callback.answer()


@router.callback_query(F.data.startswith("res_confirm:"))
async def reseller_confirm(callback: CallbackQuery, db_user: dict):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پلن پیدا نشد", show_alert=True)
        return

    async with _get_user_lock(db_user["id"]):
        existing_reseller = await db.get_reseller_by_user(db_user["id"])
        if existing_reseller and existing_reseller["panel_id"] != plan["panel_id"]:
            configs_count = await db.get_reseller_configs_count(existing_reseller["id"])
            if configs_count > 0:
                await callback.answer(
                    "❌ این پلن روی پنل دیگری است. ابتدا کانفیگ‌های فعلی خود را حذف کنید یا "
                    "پلنی از همان پنل قبلی انتخاب کنید.",
                    show_alert=True,
                )
                return

        price = plan["price"]
        deducted = await db.deduct_balance_atomic(db_user["id"], price)
        if not deducted:
            fresh_user = await db._fetchone("SELECT balance FROM users WHERE id = ?", (db_user["id"],))
            current_balance = fresh_user["balance"] if fresh_user else 0
            deficit = max(0, price - current_balance)
            mode = await _get_payment_mode(db)
            await callback.message.edit_text(
                f"❌ موجودی کیف پول کافی نیست.\nموجودی شما: {current_balance:,} تومان\n"
                f"مبلغ مورد نیاز: {price:,} تومان\nمبلغ کسری: {deficit:,} تومان",
                reply_markup=reseller_insufficient_balance_inline(plan_id, mode=mode),
            )
            await callback.answer()
            return

        now = int(time.time())
        expires_at = now + plan["duration_days"] * 86400
    await db.create_or_renew_reseller(
        db_user["id"], plan_id, plan["panel_id"], plan["volume_gb"], expires_at,
    )
    order_id, _order_code = await db.create_order(
        db_user["id"], None, plan["price"], "balance",
        f"خرید/تمدید نمایندگی: {plan['name']}",
    )
    await _reward_referral_and_notify(
        callback.bot, db, db_user["id"], plan["price"], order_id, f"نمایندگی: {plan['name']}"
    )

    text = (
        f"✅ پلن نمایندگی «{plan['name']}» با موفقیت فعال شد!\n\n"
        f"📊 حجم: {plan['volume_gb']} GB\n"
        f"⏱ مدت: {plan['duration_days']} روز\n"
        f"⏰ انقضا: {_format_reseller_expiry(expires_at)}\n\n"
        f"از دکمه زیر برای باز کردن پنل نمایندگی خود استفاده کنید 👇"
    )
    await callback.message.edit_text(text, reply_markup=reseller_status_inline(_reseller_panel_url(), False))
    await callback.answer("✅ فعال شد.")


@router.callback_query(F.data.startswith("res_topup:"))
async def reseller_card_topup_start(callback: CallbackQuery, db_user: dict):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پلن پیدا نشد", show_alert=True)
        return

    fresh_user = await db._fetchone("SELECT * FROM users WHERE id = ?", (db_user["id"],))
    balance = fresh_user["balance"] if fresh_user else db_user["balance"]
    deficit = plan["price"] - balance
    if deficit <= 0:
        await callback.answer("موجودی شما کافی است، دوباره روی تأیید بزنید.", show_alert=True)
        return

    card_enabled = (await db.get_setting("card_payment_enabled", "1")) == "1"
    if not card_enabled:
        await callback.answer("❌ پرداخت کارت به کارت دستی در حال حاضر غیرفعال است.", show_alert=True)
        return

    settings = get_settings()
    card = (await db.get_setting("card_number", "")).strip() or (settings.card_number or "").strip()
    if not card:
        await callback.answer("❌ شماره کارت هنوز توسط مدیریت ثبت نشده است. لطفاً از طریق پشتیبانی اقدام فرمایید.", show_alert=True)
        return

    await _send_card_payment_instructions(
        callback.message.answer, db, db_user["id"], deficit, reseller_plan_id=plan_id,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("cg_reseller:"))
async def cardgozar_reseller_start(callback: CallbackQuery, db_user: dict):
    plan_id = int(callback.data.split(":")[1])
    db = get_db()
    plan = await db.get_reseller_plan(plan_id)
    if not plan:
        await callback.answer("پلن پیدا نشد", show_alert=True)
        return

    fresh_user = await db._fetchone("SELECT * FROM users WHERE id = ?", (db_user["id"],))
    balance = fresh_user["balance"] if fresh_user else db_user["balance"]
    deficit = plan["price"] - balance
    if deficit <= 0:
        await callback.answer("موجودی شما کافی است، دوباره روی تأیید بزنید.", show_alert=True)
        return

    await callback.answer("⏳ در حال ایجاد فاکتور درگاه کارت‌گذر...")
    await _initiate_cardgozar_payment(
        callback.message.answer,
        db,
        db_user["id"],
        deficit,
        reseller_plan_id=plan_id,
    )


@router.callback_query(F.data.startswith("choose_pm:"))
async def choose_payment_method(callback: CallbackQuery, db_user: dict, state: FSMContext):
    parts = callback.data.split(":")
    # choose_pm:{method}:{action_type}:{target_id}:{amount}
    if len(parts) < 5:
        await callback.answer("درخواست نامعتبر است.", show_alert=True)
        return

    method = parts[1]
    action_type = parts[2]
    target_id = int(parts[3])
    amount = int(parts[4])

    db = get_db()
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    if method == "cardgozar":
        cg_enabled = (await db.get_setting("cardgozar_enabled", "1")) == "1"
        cg_api_key = (await db.get_setting("cardgozar_api_key", "")).strip()
        if not cg_enabled or not cg_api_key:
            await callback.message.answer("❌ درگاه پرداخت کارت‌گذر در حال حاضر غیرفعال است.")
            return

        kwargs = {}
        if action_type == "buy" and target_id:
            kwargs["product_id"] = target_id
            fsm_data = await state.get_data()
            if fsm_data.get("coupon_code"):
                kwargs["coupon_code"] = fsm_data.get("coupon_code")
                kwargs["discount_amount"] = int(fsm_data.get("discount_amount", 0))
        elif action_type == "renew" and target_id:
            kwargs["renew_sub_id"] = target_id
        elif action_type == "reseller" and target_id:
            kwargs["reseller_plan_id"] = target_id

        await _initiate_cardgozar_payment(
            callback.message.answer,
            db,
            db_user["id"],
            amount,
            **kwargs,
        )
    else:
        # manual card
        card_enabled = (await db.get_setting("card_payment_enabled", "1")) == "1"
        if not card_enabled:
            await callback.message.answer("❌ پرداخت کارت به کارت دستی در حال حاضر غیرفعال است.")
            return

        kwargs = {}
        if action_type == "buy" and target_id:
            kwargs["product_id"] = target_id
        elif action_type == "renew" and target_id:
            kwargs["renew_sub_id"] = target_id
        elif action_type == "reseller" and target_id:
            kwargs["reseller_plan_id"] = target_id

        payment_id = await _send_card_payment_instructions(
            callback.message.answer,
            db,
            db_user["id"],
            amount,
            **kwargs,
        )
        if action_type == "buy" and payment_id:
            fsm_data = await state.get_data()
            coupon_code = fsm_data.get("coupon_code")
            discount_amount = int(fsm_data.get("discount_amount", 0))
            if coupon_code and discount_amount:
                await db._execute(
                    "UPDATE payments SET coupon_code = ?, discount_amount = ? WHERE id = ?",
                    (coupon_code, discount_amount, payment_id),
                )


@router.callback_query(F.data.startswith("cg_verify:"))
async def cardgozar_verify_callback(callback: CallbackQuery, db_user: dict):
    payment_id = int(callback.data.split(":")[1])
    db = get_db()
    payment = await db.get_payment(payment_id)
    if not payment or payment["user_id"] != db_user["id"]:
        await callback.answer("پرداخت پیدا نشد.", show_alert=True)
        return

    # Hard-block automated verification if a manual receipt has been submitted for admin review
    if payment.get("receipt_file_id"):
        try:
            await callback.message.edit_reply_markup(
                reply_markup=cardgozar_receipt_submitted_inline(payment_id)
            )
        except Exception:
            pass

        if payment["status"] == "pending":
            await callback.answer(
                "⏳ رسید این پرداخت برای بررسی دستی ادمین ارسال شده است و امکان استعلام خودکار وجود ندارد.\n"
                "لطفاً تا بررسی و تأیید توسط مدیریت شکیبا باشید.",
                show_alert=True,
            )
            return
        elif payment["status"] == "approved":
            await callback.answer("✅ این پرداخت قبلاً توسط مدیریت بررسی و تأیید شده است.", show_alert=True)
            return
        elif payment["status"] in ("cancelled", "rejected"):
            await callback.answer("❌ این پرداخت لغو یا توسط مدیریت رد شده است.", show_alert=True)
            return

    ref_id = payment.get("gateway_ref_id") or ""

    if payment["status"] == "approved":
        order_id = payment.get("order_id")

        # Case 1: Already fulfilled successfully with active subscription or order
        if order_id and order_id > 0:
            await callback.answer("✅ این پرداخت قبلاً تأیید و سفارش شما تحویل داده شده است.", show_alert=True)
            markup = None
            extra_info = ""
            if payment.get("product_id"):
                sub_row = await db._fetchone(
                    "SELECT id, email FROM subscriptions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                    (db_user["id"],),
                )
                if sub_row:
                    markup = service_actions_inline(sub_row["id"], show_back=False)
                    extra_info = f"\n📧 اکانت شما: <code>{sub_row['email']}</code>"
            elif payment.get("renew_sub_id"):
                markup = service_actions_inline(payment["renew_sub_id"], show_back=False)
            elif payment.get("reseller_plan_id"):
                markup = main_menu()

            try:
                await callback.message.edit_text(
                    f"✅ <b>پرداخت شما قبلاً تأیید و سفارش تحویل داده شده است!</b>\n\n"
                    f"💰 مبلغ: <b>{payment['amount']:,} تومان</b>\n"
                    f"💳 کد پیگیری بانکی: <code>{ref_id or '—'}</code>"
                    f"{extra_info}\n\n"
                    f"جهت دریافت کانفیگ یا مدیریت سرویس از دکمه‌های زیر استفاده کنید 👇",
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return

        # Case 2: Payment approved (e.g. by web redirect or webhook) but fulfillment not complete
        await callback.answer("⏳ در حال استعلام و تحویل سفارش...", show_alert=False)
        ful_res = await fulfill_payment(callback.bot, db, payment_id, force=True)

        fresh_user = await db._fetchone("SELECT balance FROM users WHERE id = ?", (db_user["id"],))
        cur_bal = fresh_user["balance"] if fresh_user else db_user["balance"]

        if ful_res.get("status") in ("fulfilled", "already_fulfilled"):
            sub_id = ful_res.get("sub_id")
            if not sub_id and payment.get("product_id"):
                sub_row = await db._fetchone(
                    "SELECT id FROM subscriptions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                    (db_user["id"],),
                )
                if sub_row:
                    sub_id = sub_row["id"]
            elif not sub_id and payment.get("renew_sub_id"):
                sub_id = payment["renew_sub_id"]

            markup = service_actions_inline(sub_id, show_back=False) if sub_id else main_menu()
            await callback.answer("✅ سفارش شما با موفقیت تحویل شد!", show_alert=True)
            try:
                await callback.message.edit_text(
                    f"✅ <b>پرداخت شما تأیید و سفارش با موفقیت تحویل شد!</b>\n\n"
                    f"💰 مبلغ: <b>{payment['amount']:,} تومان</b>\n"
                    f"💳 کد پیگیری بانکی: <code>{ref_id or '—'}</code>\n\n"
                    f"از دکمه‌های زیر برای دریافت کانفیگ یا لینک اتصال استفاده کنید 👇",
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return
        elif ful_res.get("status") == "already_claimed":
            await callback.answer("⏳ سفارش شما در حال ساخت و اتصال است. لطفاً چند لحظه دیگر بررسی فرمایید.", show_alert=True)
            return
        else:
            # Fallback / manual continuation
            prompt_text = "موجودی به کیف پول شما اضافه شد. اکنون می‌توانید سفارش خود را تکمیل کنید 👇"
            markup = None
            if payment.get("renew_sub_id"):
                markup = renew_complete_inline(payment["renew_sub_id"])
            elif payment.get("reseller_plan_id"):
                markup = reseller_complete_inline(payment["reseller_plan_id"])
            elif payment.get("product_id"):
                markup = complete_purchase_inline(payment["product_id"])
            else:
                markup = main_menu()

            await callback.answer("✅ موجودی به کیف پول شما افزوده شد.", show_alert=True)
            try:
                await callback.message.edit_text(
                    f"✅ <b>پرداخت شما در درگاه کارت‌گذر با موفقیت تأیید شد!</b>\n\n"
                    f"💰 مبلغ: <b>{payment['amount']:,} تومان</b>\n"
                    f"💵 موجودی فعلی: <b>{cur_bal:,} تومان</b>\n"
                    f"💳 کد پیگیری بانکی: <code>{ref_id or '—'}</code>\n\n"
                    f"{prompt_text}",
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return

    if payment["status"] in ("cancelled", "rejected"):
        await callback.answer("❌ این پرداخت لغو شده است.", show_alert=True)
        return

    order_token = payment.get("gateway_order_token")
    if not order_token:
        await callback.answer("❌ شناسه درگاه یافت نشد.", show_alert=True)
        return

    api_key = await db.get_setting("cardgozar_api_key", "")
    secret_key = await db.get_setting("cardgozar_secret_key", "")
    client = CardGozarClient(api_key=api_key, secret_key=secret_key)

    await callback.answer("⏳ در حال استعلام پرداخت از درگاه کارت‌گذر...")
    try:
        verify_data = await client.verify_payment(order_token)
    except CardGozarError as exc:
        logger.warning("CardGozar verify error for payment #%s: %s", payment_id, exc)
        await callback.answer(t("cardgozar_pending_verification"), show_alert=True)
        return
    except Exception as exc:
        logger.exception("Unexpected error during CardGozar verify for #%s", payment_id)
        await callback.answer(f"❌ خطا در استعلام از درگاه: {exc}", show_alert=True)
        return

    is_paid = is_cardgozar_paid(verify_data)
    if not is_paid:
        await callback.answer(t("cardgozar_pending_verification"), show_alert=True)
        return

    ref_id = str(verify_data.get("ref_id") or verify_data.get("tracking_code") or "")
    payer_card = str(verify_data.get("payer_card") or "")

    approved_payment = await db.approve_gateway_payment(
        payment_id=payment_id,
        ref_id=ref_id,
        payer_card=payer_card,
        gateway_name="کارت‌گذر",
    )

    ful_res = await fulfill_payment(callback.bot, db, payment_id, force=True)

    fresh_user = await db._fetchone("SELECT balance FROM users WHERE id = ?", (db_user["id"],))
    cur_bal = fresh_user["balance"] if fresh_user else db_user["balance"]

    if ful_res.get("status") in ("fulfilled", "already_fulfilled"):
        sub_id = ful_res.get("sub_id")
        if not sub_id and payment.get("product_id"):
            sub_row = await db._fetchone(
                "SELECT id FROM subscriptions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (db_user["id"],),
            )
            if sub_row:
                sub_id = sub_row["id"]
        elif not sub_id and payment.get("renew_sub_id"):
            sub_id = payment["renew_sub_id"]

        markup = service_actions_inline(sub_id, show_back=False) if sub_id else main_menu()
        await callback.answer("✅ پرداخت شما تأیید و سفارش با موفقیت تحویل شد!", show_alert=True)
        try:
            await callback.message.edit_text(
                f"✅ <b>پرداخت شما با موفقیت تأیید و تحویل شد!</b>\n\n"
                f"💰 مبلغ: <b>{payment['amount']:,} تومان</b>\n"
                f"💳 کد پیگیری بانکی: <code>{ref_id or '—'}</code>\n\n"
                f"از دکمه‌های زیر برای دریافت کانفیگ یا لینک اتصال استفاده کنید 👇",
                reply_markup=markup,
                parse_mode="HTML",
            )
        except Exception:
            pass
    else:
        markup = None
        if payment.get("product_id"):
            markup = complete_purchase_inline(payment["product_id"])
        elif payment.get("renew_sub_id"):
            markup = renew_complete_inline(payment["renew_sub_id"])
        elif payment.get("reseller_plan_id"):
            markup = reseller_complete_inline(payment["reseller_plan_id"])

        await callback.answer("✅ پرداخت تأیید شد و به موجودی کیف پول افزوده شد.", show_alert=True)
        try:
            await callback.message.edit_text(
                f"✅ <b>پرداخت شما با موفقیت تأیید شد!</b>\n\n"
                f"💰 مبلغ: <b>{payment['amount']:,} تومان</b>\n"
                f"💵 موجودی کیف پول: <b>{cur_bal:,} تومان</b>\n"
                f"💳 کد پیگیری بانکی: <code>{ref_id or '—'}</code>\n\n"
                f"جهت ادامه و تکمیل روند سفارش روی دکمه زیر کلیک کنید 👇",
                reply_markup=markup,
                parse_mode="HTML",
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("cg_receipt:"))
async def cardgozar_receipt_callback(callback: CallbackQuery, state: FSMContext, db_user: dict):
    payment_id = int(callback.data.split(":")[1])
    db = get_db()
    payment = await db.get_payment(payment_id)
    if not payment or payment["user_id"] != db_user["id"]:
        await callback.answer("پرداخت پیدا نشد.", show_alert=True)
        return

    if payment["status"] == "approved":
        await callback.answer("✅ این پرداخت قبلاً تأیید شده است.", show_alert=True)
        return

    if payment["status"] in ("cancelled", "rejected"):
        await callback.answer("❌ این پرداخت لغو یا رد شده است.", show_alert=True)
        return

    if payment.get("receipt_file_id"):
        await callback.answer("⏳ رسید این پرداخت قبلاً ارسال شده و در انتظار بررسی ادمین است.", show_alert=True)
        return

    await state.set_state(ManualReceiptForm.waiting_for_receipt)
    inv_chat_id = callback.message.chat.id if callback.message else None
    inv_msg_id = callback.message.message_id if callback.message else None
    await state.update_data(
        manual_receipt_payment_id=payment_id,
        invoice_chat_id=inv_chat_id,
        invoice_message_id=inv_msg_id,
    )

    item_desc = "افزایش موجودی کیف پول"
    if payment.get("product_id"):
        prod = await db.get_product(payment["product_id"])
        if prod:
            item_desc = f"خرید «{prod['name']}»"
    elif payment.get("renew_sub_id"):
        item_desc = f"تمدید سرویس #{payment['renew_sub_id']}"
    elif payment.get("reseller_plan_id"):
        plan = await db.get_reseller_plan(payment["reseller_plan_id"])
        if plan:
            item_desc = f"خرید/تمدید نمایندگی «{plan['name']}»"

    await callback.answer()
    msg = (
        f"🧾 <b>ثبت و ارسال رسید دستی پرداخت کارت‌گذر</b>\n\n"
        f"▫️ سفارش: <b>{item_desc}</b> (شماره فاکتور: #{payment_id})\n"
        f"▫️ مبلغ پرداختی: <b>{payment['amount']:,} تومان</b>\n\n"
        "📸 لطفاً <b>عکس یا تصویر رسید واریزی</b> خود را در پاسخ به همین پیام ارسال فرمایید.\n"
        "به محض بررسی و تأیید ادمین، حسابتان شارژ خواهد شد."
    )
    await callback.message.answer(msg, reply_markup=cancel_kb(), parse_mode="HTML")


@router.callback_query(F.data.startswith("cg_cancel:"))
async def cardgozar_cancel_callback(callback: CallbackQuery, db_user: dict):
    payment_id = int(callback.data.split(":")[1])
    db = get_db()
    payment = await db.get_payment(payment_id)
    if not payment or payment["user_id"] != db_user["id"]:
        await callback.answer("پرداخت پیدا نشد.", show_alert=True)
        return

    if payment.get("receipt_file_id"):
        await callback.answer(
            "⏳ رسید این پرداخت برای بررسی ادمین ارسال شده است و امکان انصراف وجود ندارد.\n"
            "لطفاً منتظر بررسی مدیریت بمانید.",
            show_alert=True,
        )
        return

    if payment["status"] == "pending":
        await db._execute(
            "UPDATE payments SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
            (payment_id,),
        )
        try:
            await callback.message.edit_text("❌ پرداخت توسط شما لغو شد.")
        except Exception:
            pass
        await callback.answer("پرداخت لغو شد.")
    else:
        await callback.answer("این پرداخت قابل لغو نیست.", show_alert=True)


@router.message(F.text == t("support"))
async def support(message: Message):
    db = get_db()
    contact_enabled = await db.get_setting("support_contact_enabled", "1") == "1"
    text = ""
    if contact_enabled:
        text = await db.get_setting("support_text", t("support"))
        username = await db.get_setting("support_username", "")
        if username:
            text += f"\n\n@{username}"
        text += "\n\n"
    text += "برای پیگیری اختصاصی می‌توانید یک تیکت پشتیبانی ثبت کنید 👇"
    await message.answer(text, reply_markup=support_menu_inline(contact_enabled))


class TicketForm(StatesGroup):
    subject = State()
    message = State()
    reply = State()


@router.callback_query(F.data == "ticket_new")
async def ticket_new_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(TicketForm.subject)
    await callback.message.answer(
        "🎫 موضوع تیکت را در یک خط کوتاه بنویسید (مثلاً «مشکل اتصال به سرویس»):",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(TicketForm.subject)
async def ticket_new_subject(message: Message, state: FSMContext):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=main_menu())
        return
    await state.update_data(subject=(message.text or "").strip()[:100])
    await state.set_state(TicketForm.message)
    await message.answer("✍️ حالا توضیح کامل مشکل یا درخواستتان را بنویسید:", reply_markup=cancel_kb())


@router.message(TicketForm.message)
async def ticket_new_message(message: Message, state: FSMContext, db_user: dict, is_admin: bool):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=main_menu(is_admin))
        return
    data = await state.get_data()
    db = get_db()
    ticket_id = await db.create_ticket(db_user["id"], data.get("subject", ""), (message.text or "").strip())
    await state.clear()
    await message.answer(
        f"✅ تیکت شما با شماره #{ticket_id} ثبت شد. به‌محض پاسخ پشتیبانی، پیام دریافت خواهید کرد.",
        reply_markup=main_menu(is_admin),
    )
    for admin_id in get_settings().admin_ids:
        try:
            await message.bot.send_message(
                admin_id,
                f"🎫 تیکت جدید #{ticket_id}\n"
                f"👤 {db_user.get('full_name') or ''} (@{db_user.get('username') or '-'}) — {db_user['telegram_id']}\n"
                f"📝 موضوع: {data.get('subject', '')}\n\n{message.text}",
                reply_markup=admin_ticket_notify_inline(ticket_id),
            )
        except Exception:
            pass


async def _ticket_detail_text(db, ticket: dict) -> str:
    msgs = await db.get_ticket_messages(ticket["id"])
    status_fa = {"open": "🟢 باز", "answered": "🔵 پاسخ داده‌شده", "closed": "⚪️ بسته‌شده"}
    lines = [
        f"🎫 تیکت #{ticket['id']} — {status_fa.get(ticket['status'], ticket['status'])}",
        f"📝 موضوع: {ticket.get('subject') or '—'}\n",
    ]
    for m in msgs:
        who = "👤 شما" if m["sender"] == "user" else "🛠 پشتیبانی"
        lines.append(f"{who}:\n{m['text']}\n")
    return "\n".join(lines)


@router.callback_query(F.data.startswith("ticket_list:"))
async def ticket_list(callback: CallbackQuery, db_user: dict):
    db = get_db()
    tickets = await db.get_user_tickets(db_user["id"])
    if not tickets:
        await callback.message.edit_text(
            "📭 هنوز تیکتی ثبت نکرده‌اید.\n\nبرای ثبت تیکت جدید:",
            reply_markup=support_menu_inline(True),
        )
        await callback.answer()
        return
    await callback.message.edit_text("📋 تیکت‌های شما:", reply_markup=ticket_list_inline(tickets))
    await callback.answer()


@router.callback_query(F.data.startswith("ticket_view:"))
async def ticket_view(callback: CallbackQuery, db_user: dict):
    ticket_id = int(callback.data.split(":")[1])
    db = get_db()
    ticket = await db.get_ticket(ticket_id)
    if not ticket or ticket["user_id"] != db_user["id"]:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    text = await _ticket_detail_text(db, ticket)
    await callback.message.edit_text(text, reply_markup=ticket_detail_inline(ticket_id, ticket["status"]))
    await callback.answer()


@router.callback_query(F.data.startswith("ticket_reply:"))
async def ticket_reply_start(callback: CallbackQuery, state: FSMContext, db_user: dict):
    ticket_id = int(callback.data.split(":")[1])
    db = get_db()
    ticket = await db.get_ticket(ticket_id)
    if not ticket or ticket["user_id"] != db_user["id"]:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    if ticket["status"] == "closed":
        await callback.answer("این تیکت بسته شده است. لطفاً تیکت جدید ثبت کنید.", show_alert=True)
        return
    await state.update_data(ticket_id=ticket_id)
    await state.set_state(TicketForm.reply)
    await callback.message.answer("✍️ پاسخ خود را بنویسید:", reply_markup=cancel_kb())
    await callback.answer()


@router.message(TicketForm.reply)
async def ticket_reply_save(message: Message, state: FSMContext, db_user: dict, is_admin: bool):
    if message.text == t("cancel"):
        await state.clear()
        await message.answer(t("operation_cancelled"), reply_markup=main_menu(is_admin))
        return
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    db = get_db()
    ticket = await db.get_ticket(ticket_id) if ticket_id else None
    if not ticket or ticket["user_id"] != db_user["id"]:
        await state.clear()
        await message.answer("این تیکت دیگر در دسترس نیست.", reply_markup=main_menu(is_admin))
        return
    await db.add_ticket_message(ticket_id, "user", (message.text or "").strip())
    if ticket["status"] == "closed":
        await db.set_ticket_status(ticket_id, "open")
    await state.clear()
    await message.answer(f"✅ پاسخ شما به تیکت #{ticket_id} ارسال شد.", reply_markup=main_menu(is_admin))
    for admin_id in get_settings().admin_ids:
        try:
            await message.bot.send_message(
                admin_id,
                f"🎫 پاسخ جدید روی تیکت #{ticket_id} از طرف کاربر:\n\n{message.text}",
                reply_markup=admin_ticket_notify_inline(ticket_id),
            )
        except Exception:
            pass


# --- Referral ---

@router.message(F.text == t("referral"))
async def referral_menu(message: Message, db_user: dict):
    db = get_db()
    if await db.get_setting("referral_enabled", "0") != "1":
        await message.answer("سیستم معرفی در حال حاضر غیرفعال است.")
        return
    me = await message.bot.get_me()
    ref_code = await db.get_or_create_referral_code(db_user["id"])
    link = f"https://t.me/{me.username}?start=ref_{ref_code}"
    stats = await db.get_referral_stats(db_user["id"])
    reward_type = await db.get_setting("referral_reward_type", "percent")
    reward_value_raw = await db.get_setting("referral_reward_value", "0")
    try:
        reward_value_num = float(reward_value_raw or "0")
    except ValueError:
        reward_value_num = 0
    if reward_type == "fixed":
        reward_desc = f"{int(reward_value_num):,} تومان به ازای هر خرید موفق"
    else:
        reward_desc = f"{reward_value_num:g}٪ از مبلغ هر خرید موفق"
    text = (
        "🤝 دعوت از دوستان\n\n"
        f"با اشتراک‌گذاری لینک زیر، به ازای هر خریدی که هرکسی با این لینک وارد ربات شود انجام می‌دهد، "
        f"{reward_desc} به کیف پول شما اضافه می‌شود:\n\n"
        f"`{link}`\n\n"
        f"👥 تعداد افراد معرفی‌شده: {stats['referred_count']}\n"
        f"💰 مجموع پاداش دریافتی: {stats['total_earned']:,} تومان"
    )
    await message.answer(text, parse_mode="Markdown")


@router.message(F.text == t("faq"))
async def show_faq(message: Message):
    db = get_db()
    faqs = await db.get_faqs()
    if not faqs:
        await message.answer("❓ هنوز سوالی ثبت نشده.")
        return
    await message.answer("❓ سوالات متداول:", reply_markup=faq_inline(faqs))


@router.callback_query(F.data.startswith("faq:"))
async def faq_detail(callback: CallbackQuery):
    faq_id = int(callback.data.split(":")[1])
    db = get_db()
    faq = await db._fetchone("SELECT * FROM faq WHERE id = ?", (faq_id,))
    if not faq:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.answer(f"❓ {faq['question']}\n\n{faq['answer']}")
    await callback.answer()


@router.message(F.text == t("tutorials"))
async def show_tutorials(message: Message):
    db = get_db()
    items = await db.get_tutorials()
    if not items:
        await message.answer("📖 هنوز آموزشی ثبت نشده.")
        return
    await message.answer("📖 آموزش‌ها:", reply_markup=tutorials_inline(items))


@router.callback_query(F.data.startswith("tutorial:"))
async def tutorial_detail(callback: CallbackQuery):
    tid = int(callback.data.split(":")[1])
    db = get_db()
    item = await db._fetchone("SELECT * FROM tutorials WHERE id = ?", (tid,))
    if not item:
        await callback.answer("پیدا نشد", show_alert=True)
        return
    await callback.message.answer(f"📖 {item['title']}\n\n{item['content']}")
    await callback.answer()
