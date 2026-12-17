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

"""فلوی عضویت در اتاقِ چت.

برخلافِ matchingِ ۱به۱ (که هر دو طرف دنبالِ همون کاری‌ن و چکِ لحظه‌ای
موقعِ ورودِ نفرِ دوم کافیه)، اینجا «عرضه» (ساختِ اتاق، یا بعداً
آزادشدنِ یه جا با ترک/اخراج) از یه اکشنِ کاملاً متفاوت میاد. برای همین
جهتِ trigger برعکسه: به‌جای اینکه جستجوگر منتظرِ notification بمونه،
همون لحظه که عرضه ظاهر می‌شه (try_fill_room_from_queue) صفِ انتظار رو
فعالانه چک می‌کنه. این یعنی نه Pub/Sub لازمه نه تسکِ پابرجای
per-searcher؛ فقط همون job_queueِ استانداردِ پروژه برای تایم‌اوت،
دقیقاً مثلِ _queue_timeout_job در chat/matching.py.
"""

import logging
import time

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import metrics
import redis_client as rc
from db import (
    RoomStatus,
    deduct_coins,
    find_open_room_for_join,
    get_chat_room,
    get_display_name,
    get_room_member_ids,
    join_chat_room,
    list_open_room_ids_with_spare_capacity,
    refund_coins,
)
from keyboards import (
    cancel_room_join_keyboard,
    in_room_reply_keyboard,
    main_reply_keyboard,
    room_join_gender_keyboard,
)
from .creation import GENDER_LABELS_FA, _redis_conflict_check

logger = logging.getLogger(__name__)

ROOM_JOIN_COST = 3


async def start_join_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from .creation import _check_can_start_room_flow

    query = update.callback_query
    user_id = query.from_user.id

    blocked_reason = await _check_can_start_room_flow(user_id)
    if blocked_reason:
        await query.edit_message_text(blocked_reason)
        return

    await query.edit_message_text(
        f"دنبالِ چه نوع اتاقی می‌گردی؟ (هزینه‌ی جستجو: {ROOM_JOIN_COST} سکه)",
        reply_markup=room_join_gender_keyboard(),
    )


async def handle_join_gender_selected(update: Update, context: ContextTypes.DEFAULT_TYPE, value: str) -> None:
    from .creation import _check_can_start_room_flow

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    blocked_reason = await _check_can_start_room_flow(user_id)
    if blocked_reason:
        await query.edit_message_text(blocked_reason)
        return

    new_balance = await deduct_coins(user_id, ROOM_JOIN_COST, "chat_room_join_search")
    if new_balance is None:
        await query.edit_message_text(f"🪙 سکه‌ی کافی نداری! جستجوی اتاق {ROOM_JOIN_COST} سکه هزینه داره.")
        return

    await query.edit_message_text("🔍 دنبالِ یه اتاقِ مناسب می‌گردم...")
    await try_join_room(user_id, value, context)


async def try_join_room(user_id: int, desired_gender: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    """اول یه تلاشِ فوری می‌کنه؛ اگه اتاقِ بازِ سازگاری با جا پیدا شد،
    مستقیم claim می‌کنه. وگرنه وارد صف می‌شه و منتظرِ trigger (ساختِ
    اتاقِ جدید یا آزادشدنِ جا) یا تایم‌اوتِ ۲دقیقه‌ای می‌مونه."""
    own_gender = await rc._user_gender_str(user_id)
    room = await find_open_room_for_join(desired_gender, own_gender, restrict_to_user_gender=True)
    if room is not None:
        joined_room, error = await join_chat_room(
            user_id, room.id, conflict_check=lambda: _redis_conflict_check(user_id)
        )
        if joined_room is not None:
            await _notify_room_join_success(user_id, joined_room, context)
            return
        if error == "gender_mismatch":
            await refund_coins(user_id, ROOM_JOIN_COST, "room_join_gender_refund")
            try:
                await context.bot.send_message(
                    user_id, "⚠️ جنسیتِ پروفایلت با این اتاق نمی‌خونه؛ جستجو لغو شد و سکه‌ت برگشت."
                )
            except TelegramError:
                pass
            return
        if error in ("in_1to1", "in_queue"):
            # بینِ کلیکِ عضویت و همین لحظه، وارد چتِ ۱به۱ یا صفش شده؛
            # دیگه معنی نداره اینو تو صفِ اتاق نگه داریم، چون تا وقتی
            # اونجاست اصلاً مجازِ عضویت نیست. سکه‌ش رو همون‌جا برمی‌گردونیم.
            await refund_coins(user_id, ROOM_JOIN_COST, "room_join_conflict_refund")
            try:
                await context.bot.send_message(
                    user_id, "⚠️ همون لحظه وارد یه چتِ دیگه شدی، پس جستجو لغو شد و سکه‌ت برگشت."
                )
            except TelegramError:
                logger.warning("امکان اطلاع‌رسانیِ لغوِ عضویت به user_id=%s وجود نداشت.", user_id)
            return
        # یکی زودتر جاشو گرفت (race)؛ به‌جای اینکه اینجا تسلیم بشیم،
        # می‌ریم صف، چون سکه‌ش رو قبلاً پرداخت کرده و باید امتحانِ
        # بعدی رو هم داشته باشه.

    await rc.enqueue_room_join(user_id, desired_gender)
    context.job_queue.run_once(
        _room_join_timeout_job,
        when=rc.ROOM_JOIN_TIMEOUT_SECONDS,
        data={"user_id": user_id, "desired_gender": desired_gender},
        name=f"room_join_timeout_{user_id}",
    )
    try:
        await context.bot.send_message(
            user_id,
            "⏳ فعلاً اتاقِ خالی‌ای پیدا نشد؛ به محضِ باز شدنِ یه جا بهت خبر می‌دم.",
            reply_markup=cancel_room_join_keyboard(),
        )
    except TelegramError:
        logger.warning("امکان اطلاع‌رسانیِ صفِ عضویتِ اتاق به user_id=%s وجود نداشت.", user_id)


async def handle_cancel_room_join_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هندلر دکمه‌ی «❌ لغو جستجوی اتاق» زیرِ پیامِ صفِ انتظار؛ دقیقاً
    معادلِ handle_cancel_queue_button برای ۱به۱. اگه کاربر همین الان
    (مثلاً با trigger یا تایم‌اوت) از صف درومده باشه، فقط پیام رو پاک
    می‌کنه، دوباره چیزی رو دست نمی‌زنه."""
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    desired_gender = await rc.is_waiting_room_join(user_id)
    if desired_gender is None:
        try:
            await query.message.delete()
        except TelegramError:
            pass
        return

    if not await rc.dequeue_room_join(user_id, desired_gender):
        return  # همین لحظه claim یا منقضی شده
    _cancel_room_join_timeout_job(user_id, context)
    await refund_coins(user_id, ROOM_JOIN_COST, "room_join_cancel_refund")

    try:
        await query.message.delete()
    except TelegramError:
        pass

    try:
        await context.bot.send_message(
            user_id, "از صفِ عضویتِ اتاق خارج شدی و سکه‌ت برگشت.", reply_markup=main_reply_keyboard()
        )
    except TelegramError:
        logger.warning("امکان اطلاع‌رسانیِ لغوِ صفِ عضویتِ اتاق به user_id=%s وجود نداشت.", user_id)


async def _room_join_timeout_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """بعد از ۲ دقیقه: اگه هنوز توی صفه (یعنی trigger یا claimِ فوری
    گیرش نیاورده)، از صف درش میاره، سکه‌ش رو برمی‌گردونه، و خبرش می‌ده."""
    user_id = context.job.data["user_id"]
    desired_gender = context.job.data["desired_gender"]

    if not await rc.dequeue_room_join(user_id, desired_gender):
        return  # قبلاً claim شده؛ کاری لازم نیست

    await refund_coins(user_id, ROOM_JOIN_COST, "room_join_timeout_refund")

    try:
        await context.bot.send_message(
            user_id,
            "❌ متاسفانه اتاقِ مناسبی پیدا نشد و سکه‌ت برگشت. می‌تونی دوباره امتحان کنی.",
            reply_markup=main_reply_keyboard(),
        )
    except TelegramError:
        logger.warning("امکان اطلاع‌رسانیِ timeoutِ عضویتِ اتاق به user_id=%s وجود نداشت.", user_id)


async def try_fill_room_from_queue(room_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    """این تابع «trigger»‌ه: بعد از commitِ کاملِ یه عملیاتِ عرضه (ساختِ
    اتاقِ جدید، یا بعداً آزادشدنِ جا با ترک/اخراج) صدا زده می‌شه، نه
    داخلِ تراکنشِ همون عملیات — چون claim خودش یه تراکنشِ FOR UPDATEِ
    جداست و تودرتو کردنشون قفل رو بی‌دلیل نگه می‌داره. تا وقتی ظرفیت
    خالیه و کاندیدای سازگار تو صفه، حلقه می‌زنه (یه اتاقِ تازه‌ساخته
    می‌تونه چند نفرو یک‌جا جذب کنه، نه فقط یکی)."""
    room = await get_chat_room(room_id)
    if room is None or room.status != RoomStatus.open:
        return

    compatible_genders = rc.room_join_compatible_genders(room.gender_pref.value)

    skipped: set[int] = set()
    while True:
        candidate = await rc.peek_oldest_room_join_candidate(compatible_genders, exclude=skipped)
        if candidate is None:
            return

        candidate_id, gender_bucket = candidate
        # اول claim، بعد join: وگرنه لغو/تایم‌اوتِ هم‌زمان سکه رو پس می‌داد
        # و کاربر باز هم عضو می‌شد
        score = await rc.claim_room_join(candidate_id, gender_bucket)
        if score is None:
            continue

        joined_room, error = await join_chat_room(
            candidate_id, room_id, conflict_check=lambda: _redis_conflict_check(candidate_id)
        )

        if error == "gender_mismatch":
            # جنسیتِ این کاندیدا به این اتاق نمی‌خونه؛ تو صف می‌مونه برای اتاقِ مناسبِ بعدی
            await rc.restore_room_join(candidate_id, gender_bucket, score)
            skipped.add(candidate_id)
            continue

        if error in ("room_full", "room_not_open", "not_found"):
            # مشکل از خودِ اتاقه، نه از کاندیدا؛ با همون نوبت برمی‌گرده تو صف
            await rc.restore_room_join(candidate_id, gender_bucket, score)
            if time.time() - score >= rc.ROOM_JOIN_TIMEOUT_SECONDS:
                # تایم‌اوتش دقیقاً وسطِ claim رد شده؛ خودمون تسویه‌ش می‌کنیم
                if await rc.dequeue_room_join(candidate_id, gender_bucket):
                    await refund_coins(candidate_id, ROOM_JOIN_COST, "room_join_timeout_refund")
            return

        _cancel_room_join_timeout_job(candidate_id, context)

        if joined_room is None:
            if error in ("in_1to1", "in_queue"):
                # برخلافِ has_active_room (که یعنی جاش یه‌جایِ دیگه
                # پره)، اینجا هیچ اتاقی گیرش نیومده، پس باید سکه‌شو
                # پس بدیم، نه فقط از صف درش بیاریم.
                await refund_coins(candidate_id, ROOM_JOIN_COST, "room_join_conflict_refund")
                try:
                    await context.bot.send_message(
                        candidate_id, "⚠️ همون لحظه وارد یه چتِ دیگه شدی، پس جستجوی اتاق لغو شد و سکه‌ت برگشت."
                    )
                except TelegramError:
                    logger.warning("امکان اطلاع‌رسانیِ لغوِ عضویت به user_id=%s وجود نداشت.", candidate_id)
            continue  # کاندیدای بی‌اعتبار بود، بعدی رو امتحان کن

        await _notify_room_join_success(candidate_id, joined_room, context)


async def sweep_room_join_queue(context: ContextTypes.DEFAULT_TYPE) -> None:
    """سیفتی‌نتِ دوره‌ای: اگه trigger به هر دلیلی (مثلاً کرشِ پروسه
    بینِ commit و trigger) از دست رفته باشه، اینجا دوباره تلاش می‌شه. اول
    ورودی‌های منقضی‌ای که تایمرشون با ری‌استارت گم شده تسویه می‌شن."""
    await _refund_expired_room_joins(context)
    for room_id in await list_open_room_ids_with_spare_capacity():
        await try_fill_room_from_queue(room_id, context)


async def _refund_expired_room_joins(context: ContextTypes.DEFAULT_TYPE) -> None:
    for user_id, desired_gender, score in await rc.claim_expired_room_joins():
        try:
            await refund_coins(user_id, ROOM_JOIN_COST, "room_join_timeout_refund")
        except Exception:
            logger.exception("بازگشتِ سکه‌ی صفِ اتاق برای user_id=%s شکست خورد؛ بعداً دوباره.", user_id)
            await rc.restore_room_join(user_id, desired_gender, score)
            continue
        try:
            await context.bot.send_message(
                user_id,
                "❌ متاسفانه اتاقِ مناسبی پیدا نشد و سکه‌ت برگشت. می‌تونی دوباره امتحان کنی.",
                reply_markup=main_reply_keyboard(),
            )
        except TelegramError:
            logger.warning("امکان اطلاع‌رسانیِ timeoutِ عضویتِ اتاق به user_id=%s وجود نداشت.", user_id)


def _cancel_room_join_timeout_job(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    for job in context.job_queue.get_jobs_by_name(f"room_join_timeout_{user_id}"):
        job.schedule_removal()


async def _notify_room_join_success(user_id: int, room, context: ContextTypes.DEFAULT_TYPE) -> None:
    await rc.set_active_room(user_id, room.id)
    metrics.room_joins.inc()
    gender_label = GENDER_LABELS_FA.get(room.gender_pref.value, room.gender_pref.value)

    # بقیه‌ی اعضای *فعلیِ* اتاق (بعدِ عضویتِ تازه) باید بدونن یه نفرِ
    # جدید اومد؛ بدونِ این، اعضای قدیمی هیچ خبری از ورودِ نفرِ جدید
    # نمی‌شدن. member_ids رو *بعدِ* commitِ join_chat_room می‌خونیم،
    # پس شاملِ خودِ user_id هم هست — باید از لیستِ گیرنده‌ها کنار بره.
    display_name = await get_display_name(user_id) or "یه نفر"
    other_ids = [uid for uid in await get_room_member_ids(room.id) if uid != user_id]
    from .relay import broadcast_system_message

    await broadcast_system_message(room.id, f"{display_name} به اتاق ملحق شد.", context, member_ids=other_ids)

    try:
        await context.bot.send_message(
            user_id,
            f"✅ به یه اتاقِ {gender_label} ملحق شدی! (شماره‌ی اتاق: {room.id})\n"
            "از الان هرچی بفرستی توی اتاق relay می‌شه 👇",
            reply_markup=in_room_reply_keyboard(),
        )
    except TelegramError:
        logger.warning("امکان اطلاع‌رسانیِ عضویتِ موفق به user_id=%s وجود نداشت.", user_id)
