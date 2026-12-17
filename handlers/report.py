# Copyright (C) 2026 Dariush Lashani
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""هندلرهای «گزارش کاربر»، در دو مسیرِ کاملاً جدا:

۱. گزارشِ تک‌پیام (handle_message_report_reply/message_report_reason_callback):
   کاربر توی یه گفتگوی فعال روی پیامِ طرفِ مقابل ریپلای می‌کنه و می‌نویسه
   «گزارش»/«report»؛ فقط همون یک پیام گزارش می‌شه.
۲. گزارشِ کلِ گفتگو (start_report_after_chat/report_reason_callback):
   فقط بعد از پایانِ چت، کنارِ دکمه‌ی پاک‌کردنِ تاریخچه، و فقط تا ۲ دقیقه
   معتبره (redis_client.is_post_chat_window_active).

هر دو مسیر در نهایت یه Report تو Postgres ثبت می‌کنن و judge.py (با
DeepSeek) بر اساسِ تاریخچه‌ی متنیِ گفتگو قضاوتش می‌کنه.

اگه گزارش‌شده واقعاً مقصر باشه یه اخطار می‌گیره (با دلیل و شماره‌ی
اخطار، مثلاً «۱ از ۵»؛ اخطار پنجم خودکار بن می‌شه). اگه گزارش نادرست
باشه، این‌بار خودِ گزارش‌دهنده اخطار می‌گیره. اگه تاریخچه‌ی گفتگو قبلاً
پاک شده باشه، اصلاً قضاوتی ممکن نیست و کسی اخطار نمی‌گیره.
"""

import base64
import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import redis_client as rc
from db import ReportReason, create_chat_report, has_chat_report
from keyboards import message_report_reason_keyboard, report_reason_keyboard
from verdict_notify import notify_chat_verdict, notify_profile_verdict

logger = logging.getLogger(__name__)

ALREADY_REPORTED_TEXT = "ℹ️ این گفتگو رو قبلاً گزارش دادی."


async def handle_message_report_reply(
    update: Update, context: ContextTypes.DEFAULT_TYPE, partner_id: int, replied_message
) -> None:
    """وقتی کاربر با ریپلای‌کردنِ «گزارش»/«report» روی پیامِ طرفِ مقابل
    (نه پیامِ خودش)، می‌خواد فقط همون یک پیام رو گزارش بده. گزارشِ کلِ
    گفتگو دیگه از اینجا ممکن نیست؛ فقط از دکمه‌ی «🚫 گزارش این گفتگو»
    بعدِ پایانِ چت (start_report_after_chat)."""
    reporter_id = update.effective_user.id

    if await rc.is_own_message(reporter_id, replied_message.message_id):
        await update.message.reply_text("فقط می‌تونی پیامِ طرفِ مقابل رو گزارش بدی، نه پیامِ خودتو.")
        return

    if replied_message.text:
        excerpt = replied_message.text
    elif replied_message.caption:
        excerpt = replied_message.caption
    else:
        excerpt = "(پیامِ غیرمتنی: عکس/ویس/ویدیو و امثالش)"

    session_id = await rc.get_session_id(reporter_id)
    token = await rc.store_message_report_context(reporter_id, partner_id, session_id, excerpt)
    keyboard = message_report_reason_keyboard(token)
    await update.message.reply_text("دلیلِ گزارشِ این پیام رو انتخاب کن:", reply_markup=keyboard)


async def message_report_reason_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if query.data == "msgreport:cancel":
        await query.edit_message_text("گزارش لغو شد.")
        return

    # format: msgreport:reason:<code>:<token>
    _, _, reason_code, token = query.data.split(":")
    report_context = await rc.pop_message_report_context(token)
    if report_context is None or report_context["reporter_id"] != query.from_user.id:
        await query.edit_message_text("⚠️ این درخواستِ گزارش دیگه معتبر نیست (منقضی شده).")
        return

    reporter_id = query.from_user.id
    reported_id = report_context["reported_id"]
    session_id = report_context["session_id"]
    message_excerpt = report_context["message_excerpt"]

    report_id = await create_chat_report(reporter_id, reported_id, session_id, ReportReason(reason_code))
    if report_id is None:
        await query.edit_message_text(ALREADY_REPORTED_TEXT)
        return

    await query.edit_message_text(
        "✅ گزارشِ این پیام ثبت شد و در حال بررسی توسطِ سیستمِ قضاوتِ ماست... ⏳"
    )

    await rc.push_ai_job({
        "type": "chat_report",
        "report_id": report_id,
        "session_id": session_id,
        "reporter_id": reporter_id,
        "reported_id": reported_id,
        "reason": reason_code,
        "details": f"کاربر مشخصاً همین پیام رو گزارش کرده: {message_excerpt}",
    })


async def _resolve_chat_ref(token: str, clicker_id: int) -> tuple[int, int | None] | None:
    """(reported_id, session_id) رو فقط برای کسی برمی‌گردونه که خودش یکی
    از دو طرفِ همون گفتگو بوده."""
    chat_ref = await rc.get_callback_ref(token)
    if chat_ref is None or clicker_id not in chat_ref["users"]:
        return None
    user_a, user_b = chat_ref["users"]
    return (user_b if clicker_id == user_a else user_a), chat_ref["session_id"]


async def start_report_after_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هندلر دکمه‌ی «🚫 گزارش این گفتگو» که بعد از پایانِ چت (کنارِ دکمه‌ی
    پاک‌کردنِ تاریخچه) نشون داده می‌شه. چون در این حالت دیگه rc.get_partner
    خالیه (چت تموم شده)، reported_id و session_id از مرجعِ سمتِ سرور
    (rc.get_callback_ref) خونده می‌شن. این دکمه دقیقاً همون مهلتِ ۲دقیقه‌ایِ دکمه‌ی پاکسازیِ
    تاریخچه رو داره (redis_client.is_post_chat_window_active) — بعد از
    اون، تاریخچه‌ی متنیِ گفتگو خودکار پاک شده و دیگه چیزی برای قضاوتِ
    AI باقی نمونده."""
    query = update.callback_query
    await query.answer()

    chat_ref_token = query.data.split(":", 1)[1]
    reporter_id = query.from_user.id
    target = await _resolve_chat_ref(chat_ref_token, reporter_id)
    if target is None:
        await query.message.reply_text("⚠️ این درخواست دیگه معتبر نیست (مهلتِ ۲دقیقه‌ای گذشته).")
        return
    reported_id, session_id = target

    if session_id is not None and not await rc.is_post_chat_window_active(session_id, reporter_id, reported_id):
        await query.message.reply_text("⚠️ این درخواست دیگه معتبر نیست (مهلتِ ۲دقیقه‌ای گذشته).")
        return

    # این گفتگو اصلاً پیامی نداشته (offer_history_deletion هم به همین
    # دلیل اصلاً این دکمه رو نشون نمی‌ده، ولی این چک دفاعیه برای هر
    # حالتِ لبه‌ی دیگه‌ای که این callback رسیده باشه)؛ گزارش‌دادن بدونِ
    # هیچ متنی معنی نداره و فقط یه Report/AI job الکی می‌سازه.
    if not await rc.has_chat_history(reporter_id, session_id) and not await rc.has_chat_history(reported_id, session_id):
        await query.message.reply_text("ℹ️ این گفتگو هیچ پیامی نداشت؛ چیزی برای گزارش‌دادن وجود نداره.")
        return

    if session_id is not None and await has_chat_report(reporter_id, session_id):
        await query.message.reply_text(ALREADY_REPORTED_TEXT)
        return

    keyboard = report_reason_keyboard(chat_ref_token)
    await query.message.reply_text("دلیل گزارش رو انتخاب کن:", reply_markup=keyboard)


async def report_reason_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if query.data == "report:cancel":
        await query.edit_message_text("گزارش لغو شد.")
        return

    # format: report:reason:<code>:<chat_ref>
    _, _, reason_code, chat_ref_token = query.data.split(":", 3)
    reporter_id = query.from_user.id
    target = await _resolve_chat_ref(chat_ref_token, reporter_id)
    if target is None:
        await query.edit_message_text("⚠️ این درخواستِ گزارش دیگه معتبر نیست (منقضی شده).")
        return
    reported_id, session_id = target

    # بین انتخابِ «گزارش» و انتخابِ دلیل ممکنه مهلتِ ۲دقیقه تموم شده و تاریخچه پاک شده باشه
    if session_id is not None and not await rc.is_post_chat_window_active(session_id, reporter_id, reported_id):
        await query.edit_message_text("⚠️ این درخواستِ گزارش دیگه معتبر نیست (مهلتِ ۲دقیقه‌ای گذشته).")
        return

    report_id = await create_chat_report(reporter_id, reported_id, session_id, ReportReason(reason_code))
    if report_id is None:
        await query.edit_message_text(ALREADY_REPORTED_TEXT)
        return

    await query.edit_message_text(
        "✅ گزارش شما ثبت شد و در حال بررسی توسطِ سیستمِ قضاوتِ ماست... ⏳"
    )

    await rc.push_ai_job({
        "type": "chat_report",
        "report_id": report_id,
        "session_id": session_id,
        "reporter_id": reporter_id,
        "reported_id": reported_id,
        "reason": reason_code,
        "details": None,
    })


# گزارشِ پروفایل (عکس/نام/بیو)، جدا از گزارشِ رفتار در گفتگو
async def handle_profile_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هندلر دکمه‌ی «🚩 گزارش پروفایل» زیر پروفایلِ طرف مقابل در چت.
    تمام مشخصاتِ پروفایل (عکس، نام، بیو) به Gemini Vision داده می‌شه؛
    اگه واقعاً محتوای نامناسب داشت، کاربر بلافاصله بلاک و گزارش‌دهنده
    ۵ سکه پاداش می‌گیره؛ اگه گزارش اشتباه بود، گزارش‌دهنده یک اخطار
    می‌گیره."""
    from db import create_profile_report, get_user_by_referral_code, get_user_profile_snapshot
    from profile_judge import judge_profile_report

    query = update.callback_query
    await query.answer()

    target = await get_user_by_referral_code(query.data.split(":", 1)[1])
    if target is None:
        await query.message.reply_text("⚠️ این دکمه دیگه معتبر نیست؛ پروفایل رو دوباره باز کن.")
        return
    reported_id = target.id
    reporter_id = query.from_user.id

    if reported_id == reporter_id:
        await query.message.reply_text("نمی‌تونی پروفایلِ خودت رو گزارش بدی 🙂")
        return

    snapshot = await get_user_profile_snapshot(reported_id)
    if snapshot is None:
        await query.message.reply_text("پروفایلِ این کاربر در دسترس نیست.")
        return

    profile_report_id = await create_profile_report(reporter_id, reported_id)
    if profile_report_id is None:
        await query.message.reply_text("ℹ️ این پروفایل قبلاً گزارش یا رسیدگی شده. فعلاً نمی‌شه دوباره گزارشش داد.")
        return

    await query.message.reply_text("🚩 گزارشِ پروفایل ثبت شد و در حال بررسی توسطِ سیستمِ قضاوتِ ماست... ⏳")

    image_b64 = None
    if snapshot.get("photo_file_id"):
        try:
            tg_file = await context.bot.get_file(snapshot["photo_file_id"])
            image_bytes = bytes(await tg_file.download_as_bytearray())
            image_b64 = base64.b64encode(image_bytes).decode()
        except TelegramError:
            logger.warning("امکانِ دانلودِ عکسِ پروفایل برای بررسیِ AI وجود نداشت.")

    await rc.push_ai_job({
        "type": "profile_report",
        "profile_report_id": profile_report_id,
        "reporter_id": reporter_id,
        "reported_id": reported_id,
        "snapshot": snapshot,
        "image_b64": image_b64,
    })


