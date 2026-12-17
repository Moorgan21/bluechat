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

"""هندلرهای «جستجوی کاربران»: matching هدفمند با فیلترِ جنسیت/سن/استان/
شهر/فاصله، برخلافِ matching کاملاً تصادفیِ chat.py.

فیلترها توی context.user_data می‌مونن (per-session، برای این مقیاس
کافیه). matching هنوز از صفِ Redis استفاده می‌کنه، فقط قبل از جفت‌کردن
پروفایلِ کاندیدا از Postgres چک می‌شه.

فیلترِ شهر بدونِ فیلترِ استان معنی نداره (کدوم استانِ اون شهر؟)، پس
دکمه‌ی «فیلتر بر اساسِ شهر» تا وقتی استان انتخاب نشده باشه فعال نمی‌شه؛
انتخابِ استانِ جدید هم خودکار فیلترِ شهرِ استانِ قبلی رو پاک می‌کنه.
انتخابِ استان بدونِ شهر مشکلی نداره — جستجو فقط بر اساسِ استان انجام
می‌شه.

فیلترِ فاصله (همون گزینه‌های شعاعیِ handlers/nearby.py: ۵/۱۰/۲۰/۵۰
کیلومتر یا «نزدیک‌ترین آدمِ ممکن») به موقعیتِ مکانیِ ثبت‌شده نیاز داره؛
بدونِ اون، دکمه‌ی فیلترِ فاصله صراحتاً می‌گه اول باید از «افراد نزدیک»
موقعیت رو به اشتراک بذاری."""

from datetime import datetime

from geoalchemy2.functions import ST_DWithin, ST_Distance
from sqlalchemy import select
from telegram import Update
from telegram.ext import ContextTypes

import redis_client as rc
from sqlalchemy import or_

from db import MIN_AGE, Gender, User, async_session, deduct_coins, get_block_related_ids, get_or_create_user, refund_coins
from handlers.chat import check_room_conflict, try_match
from keyboards import search_city_keyboard, search_distance_keyboard, search_province_keyboard, search_users_keyboard

FILTERS_KEY = "search_filters"  # {"gender", "min_age", "max_age", "province", "city", "distance": km|"closest"}

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _to_fa(n: int) -> str:
    return str(n).translate(_FA_DIGITS)


async def show_search_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    filters_ = context.user_data.get(FILTERS_KEY, {})
    gender_label = {"male": "مرد", "female": "زن", None: "بدون فیلتر"}.get(filters_.get("gender"))
    age_range = filters_.get("age_range", "بدون فیلتر")
    province_label = filters_.get("province") or "بدون فیلتر"
    city_label = filters_.get("city") or "بدون فیلتر"
    distance_val = filters_.get("distance")
    if distance_val == "closest":
        distance_label = "نزدیک‌ترین آدم ممکن"
    elif distance_val:
        distance_label = f"{_to_fa(distance_val)} کیلومتری"
    else:
        distance_label = "بدون فیلتر"

    text = (
        "🔮 جستجوی هدفمند کاربران\n\n"
        f"فیلتر جنسیت: {gender_label}\n"
        f"فیلتر سن: {age_range}\n"
        f"فیلتر استان: {province_label}\n"
        f"فیلتر شهر: {city_label}\n"
        f"فیلتر فاصله: {distance_label}\n\n"
        "می‌تونی فیلترها رو تنظیم کنی و بعد جستجو رو شروع کنی."
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=search_users_keyboard())
    else:
        await update.message.reply_text(text, reply_markup=search_users_keyboard())


async def search_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]

    if action == "filter_gender":
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("👨 مرد", callback_data="searchgender:male"),
                    InlineKeyboardButton("👩 زن", callback_data="searchgender:female"),
                ],
                [InlineKeyboardButton("❌ حذف فیلتر", callback_data="searchgender:none")],
                [InlineKeyboardButton("🔙 بازگشت", callback_data="menu:search")],
            ]
        )
        await query.edit_message_text("جنسیت مدنظرت رو انتخاب کن:", reply_markup=keyboard)

    elif action == "filter_age":
        context.user_data["awaiting_search_age"] = True
        await query.edit_message_text(
            "بازه‌ی سنی رو به فرمت «حداقل-حداکثر» بفرست (مثلاً 20-30):"
        )

    elif action == "filter_province":
        await query.edit_message_text("استان مدنظرت رو انتخاب کن:", reply_markup=search_province_keyboard())

    elif action == "filter_city":
        # شهر بدونِ استان معنی نداره (کدومِ استان؟)، پس قبلش باید استان
        # انتخاب شده باشه؛ وگرنه صراحتاً می‌گیم اول استان رو انتخاب کن.
        filters_ = context.user_data.get(FILTERS_KEY, {})
        province = filters_.get("province")
        if not province:
            await query.edit_message_text(
                "⚠️ اول باید یه استان انتخاب کنی؛ بعدش می‌تونی فیلترِ شهر رو هم بزنی.",
                reply_markup=search_users_keyboard(),
            )
            return
        await query.edit_message_text("شهر مدنظرت رو انتخاب کن:", reply_markup=search_city_keyboard(province))

    elif action == "filter_distance":
        # این فیلتر به همون موقعیتِ مکانی‌ای نیاز داره که «افراد نزدیک» ثبت می‌کنه
        async with async_session() as session:
            me = await get_or_create_user(session, query.from_user.id)
            has_location = me.location is not None
        if not has_location:
            await query.edit_message_text(
                "⚠️ این فیلتر به موقعیتِ مکانی نیاز داره. اول از بخشِ «📍 افراد نزدیک» موقعیتت رو به اشتراک بذار.",
                reply_markup=search_users_keyboard(),
            )
            return
        await query.edit_message_text("محدوده‌ی فاصله رو انتخاب کن:", reply_markup=search_distance_keyboard())

    elif action == "go":
        await run_search(update, context)


async def search_gender_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]

    filters_ = context.user_data.setdefault(FILTERS_KEY, {})
    filters_["gender"] = None if value == "none" else value

    await show_search_menu(update, context)


async def search_province_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]

    filters_ = context.user_data.setdefault(FILTERS_KEY, {})
    if value == "none":
        filters_.pop("province", None)
        filters_.pop("city", None)
    else:
        filters_["province"] = value
        # تغییرِ استان یعنی فیلترِ شهرِ استانِ قبلی (اگه بوده) دیگه معتبر نیست
        filters_.pop("city", None)

    await show_search_menu(update, context)


async def search_city_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]

    filters_ = context.user_data.setdefault(FILTERS_KEY, {})
    if value == "none":
        filters_.pop("city", None)
    else:
        filters_["city"] = value

    await show_search_menu(update, context)


async def search_distance_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    value = query.data.split(":", 1)[1]

    filters_ = context.user_data.setdefault(FILTERS_KEY, {})
    if value == "none":
        filters_.pop("distance", None)
    elif value == "closest":
        filters_["distance"] = "closest"
    else:
        filters_["distance"] = int(value)

    await show_search_menu(update, context)


async def search_city_page_callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, province, page_str = query.data.split(":", 2)
    await query.edit_message_reply_markup(reply_markup=search_city_keyboard(province, int(page_str)))


async def handle_search_age_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not context.user_data.get("awaiting_search_age"):
        return False

    text = (update.message.text or "").strip()
    parts = text.split("-")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        await update.message.reply_text("فرمت درست نیست. مثال: 20-30 دوباره بفرست:")
        return True

    min_age, max_age = int(parts[0]), int(parts[1])
    if min_age > max_age or min_age < MIN_AGE or max_age > 99:
        await update.message.reply_text("بازه‌ی نامعتبره. یه بازه‌ی منطقی بین ۱۳ تا ۹۹ بفرست:")
        return True

    filters_ = context.user_data.setdefault(FILTERS_KEY, {})
    filters_["min_age"] = min_age
    filters_["max_age"] = max_age
    filters_["age_range"] = f"{min_age} تا {max_age} سال"
    context.user_data.pop("awaiting_search_age", None)

    await update.message.reply_text("✅ فیلتر سن ثبت شد.")
    await show_search_menu(update, context)
    return True


async def run_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """صف انتظار Redis رو با فیلترهای Postgres ترکیب می‌کنه: کاندیداهای
    صف رو می‌گیره، پروفایلشون رو در Postgres چک می‌کنه، و اولین match
    منطبق با فیلتر رو جفت می‌کنه. اگه کسی پیدا نشد، به‌صورت معمولی به
    صف عمومی اضافه می‌شه."""
    from handlers.profile import is_profile_complete, start_onboarding

    query = update.callback_query
    user_id = query.from_user.id
    filters_ = context.user_data.get(FILTERS_KEY, {})

    async with async_session() as session:
        me = await get_or_create_user(session, user_id)
        my_gender = me.gender.value if me.gender is not None else None
        if not is_profile_complete(me):
            await query.answer()
            await start_onboarding(update, context)
            return

    room_conflict = await check_room_conflict(user_id)
    if room_conflict:
        await query.edit_message_text(room_conflict)
        return

    if await rc.get_partner(user_id) is not None:
        await query.edit_message_text("الان توی یه گفتگو هستی.")
        return

    # توی صفه: نه دوباره سکه کم کن نه دوباره وارد صف شو
    if await rc.is_waiting(user_id):
        await query.edit_message_text("در حال حاضر توی صف انتظاری. کمی صبر کن 🙂")
        return

    # کسر سکه اگه فیلتر جنسیت داشت
    gender_filter = filters_.get("gender")
    if gender_filter:
        new_balance = await deduct_coins(user_id, rc.CHAT_COIN_COST, "gender_search")
        if new_balance is None:
            await query.edit_message_text(
                f"🪙 سکه‌ی کافی نداری!\n"
                f"جستجو با فیلتر جنسیت {rc.CHAT_COIN_COST} سکه هزینه داره.\n"
                "برای جستجوی رایگان فیلتر جنسیت رو حذف کن."
            )
            return
        await rc.set_chat_payer(user_id)

    blocked_ids = await get_block_related_ids(user_id)
    candidate_ids: list[int] = []
    for gender in rc.PARTNER_GENDERS:
        members = await rc.r.zrange(rc.KEY_WAITING_QUEUE_BY_GENDER.format(gender=gender), 0, -1)
        candidate_ids.extend(int(m) for m in members if int(m) != user_id and int(m) not in blocked_ids)

    matched_id = None
    match_ids: list[int] = []
    if candidate_ids and (
        filters_.get("gender") or filters_.get("min_age") or filters_.get("province") or filters_.get("distance")
    ):
        async with async_session() as session:
            # فیلترِ فاصله یه سشنِ تازه برای خواندنِ موقعیتِ خودِ کاربر
            # لازم داره (نه همونی که بالاتر برای چکِ profile_complete
            # باز و بسته شد) تا از مشکلِ detached instance جلوگیری بشه.
            distance_filter = filters_.get("distance")
            me_location = None
            if distance_filter:
                me_row = await session.get(User, user_id)
                if me_row is not None:
                    me_location = me_row.location
            has_distance_filter = distance_filter is not None and me_location is not None

            if has_distance_filter:
                distance_col = ST_Distance(User.location, me_location).label("distance_m")
                stmt = select(User, distance_col).where(User.id.in_(candidate_ids))
            else:
                stmt = select(User).where(User.id.in_(candidate_ids))

            stmt = stmt.where(User.is_banned.is_(False), or_(User.age.is_(None), User.age >= MIN_AGE))
            if filters_.get("gender"):
                stmt = stmt.where(User.gender == Gender(filters_["gender"]))
            if filters_.get("min_age") and filters_.get("max_age"):
                stmt = stmt.where(User.age >= filters_["min_age"], User.age <= filters_["max_age"])
            if filters_.get("province"):
                stmt = stmt.where(User.province == filters_["province"])
            if filters_.get("city"):
                stmt = stmt.where(User.city == filters_["city"])

            if has_distance_filter:
                stmt = stmt.where(User.location.isnot(None))
                if distance_filter != "closest":
                    stmt = stmt.where(ST_DWithin(User.location, me_location, distance_filter * 1000))
                stmt = stmt.order_by(distance_col.asc())

            result = await session.execute(stmt)
            matches = [row[0] for row in result.all()] if has_distance_filter else result.scalars().all()
            match_ids = [m.id for m in matches]

    # کاندیدا هم ترجیحِ جنسیتیِ خودش رو داره (مثلاً «فقط دختر»)؛ باید با
    # جنسیتِ ما بخونه. اولین کاندیدای سازگار و claim‌شده انتخاب می‌شه.
    for cand_id in match_ids:
        cand_desired = await rc.get_desired_gender(cand_id)
        if cand_desired is not None and cand_desired != my_gender:
            continue
        # claim و جفت‌شدن توی یه اسکریپتِ اتمیک
        claim = await rc.claim_waiting_partner(user_id, cand_id)
        if claim == rc.ALREADY_PAIRED:
            if await rc.pop_chat_payer(user_id):
                await refund_coins(user_id, rc.CHAT_COIN_COST, "search_failed_refund")
            await query.edit_message_text("الان توی یه گفتگو هستی.")
            return
        if claim == 1:
            matched_id = cand_id
            break

    if matched_id is not None:
        from handlers.chat.matching import _unpin_queue_message
        import metrics

        await _unpin_queue_message(matched_id, context)
        metrics.chats_started.inc()
        await query.edit_message_text("✅ یک کاربر منطبق با فیلترهات پیدا شد! گفتگو شروع شد.")
        from db import ChatSession, increment_total_chats
        from keyboards import in_chat_reply_keyboard

        async with async_session() as session:
            chat_session = ChatSession(user_a_id=user_id, user_b_id=matched_id)
            session.add(chat_session)
            await session.commit()
            await session.refresh(chat_session)
            if not await rc.set_session_id(user_id, matched_id, chat_session.id):
                chat_session.ended_at = datetime.utcnow()
                await session.commit()
                return

        await increment_total_chats([user_id, matched_id])

        await context.bot.send_message(
            user_id, "گفتگو شروع شد. از دکمه‌های پایین استفاده کن.", reply_markup=in_chat_reply_keyboard()
        )
        await context.bot.send_message(
            matched_id,
            "✅ یک کاربر با فیلتر جستجو به شما وصل شد! گفتگو شروع شد.",
            reply_markup=in_chat_reply_keyboard(),
        )
    else:
        await query.edit_message_text(
            "الان کاربری با این فیلترها آنلاین نیست. تو رو به صف عمومی اضافه می‌کنم..."
        )
        await try_match(user_id, context, filters_.get("gender"))
