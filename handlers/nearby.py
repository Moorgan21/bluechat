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

"""هندلرهای «افراد نزدیک»، با PostGIS.

به‌جای محاسبه‌ی دستیِ فاصله در پایتون (Haversine) از توابعِ مکانیِ
PostGIS استفاده می‌کنیم: ST_DWithin برای فیلترِ شعاعیِ سریع با ایندکس
GiST، و ST_Distance برای فاصله‌ی دقیق موقعِ مرتب‌سازی. این کوئری‌ها
مستقیم تو دیتابیس با ایندکس اجرا می‌شن، پس با ده‌ها هزار کاربر هم
سریع می‌مونن.

توی هر شعاع حداکثر NEARBY_RESULT_LIMIT (۵۰) نفر از Postgres گرفته
می‌شن (مرتب‌شده بر اساسِ فاصله، برای اینکه دقیقاً نزدیک‌ترین‌ها باشن نه
هرچی)، ولی ترتیبِ نهاییِ نمایش بر اساسِ last_seenِ Redis (زودترین
آنلاینی اول) دوباره مرتب می‌شه، چون آنلاین‌بودن برای شروعِ گفتگو
مهم‌تر از چند دهم کیلومتر فرقِ فاصله‌ست. صفحه‌بندی (NEARBY_PAGE_SIZE
نفر در هر صفحه) روی همین لیستِ نهایی، تو پایتون انجام می‌شه — چون
مرتب‌سازی بر اساسِ last_seen (که تو Redis‌ه) با OFFSET/LIMIT خودِ
Postgres ممکن نیست.
"""

from datetime import datetime, timedelta

from geoalchemy2.functions import ST_DWithin, ST_Distance
from sqlalchemy import select
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import ContextTypes

import redis_client as rc
from sqlalchemy import or_

from db import MIN_AGE, User, async_session, get_or_create_user, make_point
from keyboards import main_reply_keyboard, nearby_keyboard

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _to_fa(n: int) -> str:
    return str(n).translate(_FA_DIGITS)


LOCATION_MAX_AGE_DAYS = 30  # موقعیت‌های قدیمی‌تر از این، در جستجو نادیده گرفته می‌شن
DEFAULT_NEARBY_RADIUS_KM = 50  # شعاعِ پیش‌فرض وقتی کاربر هنوز فیلترِ شعاعی انتخاب نکرده (مثلاً بلافاصله بعدِ اشتراک‌گذاریِ موقعیت)
NEARBY_RESULT_LIMIT = 50  # حداکثرِ کلِ نتایج در هر شعاع
NEARBY_PAGE_SIZE = 20  # تعدادِ نمایش‌داده‌شده در هر صفحه


LOCATION_UPDATE_MAX_PER_WINDOW = 3
LOCATION_UPDATE_WINDOW_SECONDS = 60 * 60


def _distance_label(distance_m: float) -> str:
    """فاصله فقط به‌صورتِ بازه‌ی درشت (نه ۱۰۰ متری) نشون داده می‌شه."""
    km = distance_m / 1000
    if km < 2:
        return "کمتر از ۲ کیلومتر"
    step = 5 if km < 20 else 10
    upper = int(-(-km // step) * step)
    return f"حدود {_to_fa(upper - step)} تا {_to_fa(upper)} کیلومتر"


async def show_nearby_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_user = update.effective_user
    async with async_session() as session:
        user = await get_or_create_user(session, telegram_user.id)
        has_location = user.location is not None

    text = (
        "📍 افراد نزدیک\n\n"
        "برای استفاده از این بخش باید موقعیت مکانی‌ت رو (فقط برای پیدا کردن "
        "افراد اطراف، نه نمایش آدرس دقیق) به اشتراک بذاری.\n"
        "موقعیت تو هیچ‌وقت به کاربر دیگه‌ای مستقیماً نشون داده نمی‌شه؛ فقط فاصله‌ی "
        "تقریبی محاسبه می‌شه.\n\n"
        "بعد از اشتراک‌گذاری، می‌تونی محدوده‌ی جستجو رو انتخاب کنی: ۵، ۱۰، ۲۰ یا ۵۰ "
        "کیلومتری."
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=nearby_keyboard(has_location))
    else:
        await update.message.reply_text(text, reply_markup=nearby_keyboard(has_location))


async def request_location_share(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📍 اشتراک‌گذاری موقعیت من", request_location=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await query.message.reply_text(
        "لطفاً با دکمه‌ی زیر موقعیتت رو بفرست:", reply_markup=keyboard
    )


async def handle_location_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    location = update.message.location
    telegram_user = update.effective_user

    # با موقعیتِ جعلی و چندبار تغییر دادنش می‌شد با فاصله‌ی دقیق جای آدم‌ها رو
    # پیدا کرد (trilateration). پس تعدادِ آپدیتِ موقعیت محدود می‌شه و خودِ
    # موقعیت به شبکه‌ی ~۱ کیلومتری گرد می‌شه (دقتِ ذخیره‌شده از اول کم می‌شه).
    key = f"bluechat:loc_updates:{telegram_user.id}"
    count = await rc.r.incr(key)
    if count == 1:
        await rc.r.expire(key, LOCATION_UPDATE_WINDOW_SECONDS)
    if count > LOCATION_UPDATE_MAX_PER_WINDOW:
        await update.message.reply_text(
            "⚠️ بیش از حد موقعیتت رو تغییر دادی. یه ساعت دیگه دوباره امتحان کن.",
            reply_markup=main_reply_keyboard(),
        )
        return

    async with async_session() as session:
        user = await get_or_create_user(session, telegram_user.id)
        user.location = make_point(round(location.latitude, 2), round(location.longitude, 2))
        user.location_updated_at = datetime.utcnow()
        await session.commit()

    await update.message.reply_text(
        "✅ موقعیتت ثبت شد. حالا می‌تونی افراد نزدیکت رو ببینی.",
        reply_markup=main_reply_keyboard(),
    )
    await show_nearby_users(update, context)


async def delete_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    telegram_user = query.from_user

    async with async_session() as session:
        user = await get_or_create_user(session, telegram_user.id)
        user.location = None
        user.location_updated_at = None
        await session.commit()

    await query.edit_message_text("موقعیت تو حذف شد.", reply_markup=nearby_keyboard(has_location=False))


async def show_nearby_users(
    update: Update, context: ContextTypes.DEFAULT_TYPE, radius_km: int = DEFAULT_NEARBY_RADIUS_KM, page: int = 0
) -> None:
    """توی شعاعِ مشخص‌شده (کیلومتر) تا NEARBY_RESULT_LIMIT نفر می‌گیره،
    بر اساسِ زودترین آنلاینی (last_seenِ Redis) مرتب می‌کنه، و صفحه‌ی
    خواسته‌شده (هرکدوم NEARBY_PAGE_SIZE نفر) رو نشون می‌ده."""
    telegram_user = update.effective_user
    cutoff = datetime.utcnow() - timedelta(days=LOCATION_MAX_AGE_DAYS)

    async with async_session() as session:
        me = await get_or_create_user(session, telegram_user.id)
        if me.location is None:
            text = "اول باید موقعیتت رو ثبت کنی."
            if update.callback_query:
                await update.callback_query.answer()
                await update.callback_query.edit_message_text(text, reply_markup=nearby_keyboard(False))
            else:
                await update.message.reply_text(text, reply_markup=nearby_keyboard(False))
            return

        distance_col = ST_Distance(User.location, me.location).label("distance_m")
        stmt = (
            select(User, distance_col)
            .where(
                User.id != me.id,
                User.is_banned.is_(False),
                or_(User.age.is_(None), User.age >= MIN_AGE),
                User.location.isnot(None),
                User.location_updated_at >= cutoff,
                ST_DWithin(User.location, me.location, radius_km * 1000),
            )
            .order_by(distance_col.asc())
            .limit(NEARBY_RESULT_LIMIT)
        )
        result = await session.execute(stmt)
        candidates = result.all()  # list of (User, distance_m), حداکثر ۵۰ تا، فعلاً بر اساسِ فاصله مرتب

    if not candidates:
        text = f"فعلاً کسی توی {_to_fa(radius_km)} کیلومتری‌ت پیدا نشد. بعداً دوباره امتحان کن."
        keyboard = nearby_keyboard(True, radius_km=radius_km, page=0, has_next=False)
    else:
        last_seen_map = await rc.get_last_seen_many([c[0].id for c in candidates])
        # ترتیبِ نهایی: زودترین آنلاینی اول (کسی که last_seen نداره، آخرِ همه)
        candidates.sort(key=lambda c: last_seen_map.get(c[0].id, -1), reverse=True)

        total = len(candidates)
        start = page * NEARBY_PAGE_SIZE
        end = min(start + NEARBY_PAGE_SIZE, total)
        page_candidates = candidates[start:end]

        lines = [f"📍 کاربرانِ توی {_to_fa(radius_km)} کیلومتری‌ت ({_to_fa(total)} نفر):\n"]
        for candidate, distance_m in page_candidates:
            name = candidate.display_name or "کاربر ناشناس"
            profile_line = f"/user_{candidate.referral_code}" if candidate.referral_code else "—"
            online_label = rc.format_last_seen(last_seen_map.get(candidate.id))
            lines.append(
                f"• {name} ({profile_line})\n"
                f"  📏 {_distance_label(distance_m)} — {online_label}"
            )
        text = "\n".join(lines)
        keyboard = nearby_keyboard(True, radius_km=radius_km, page=page, has_next=end < total)

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, reply_markup=keyboard)
    else:
        await update.message.reply_text(text, reply_markup=keyboard)
