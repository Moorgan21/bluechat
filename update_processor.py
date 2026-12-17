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

"""پردازشِ هم‌زمانِ آپدیت‌ها، ولی با ترتیبِ تضمین‌شده برای هر کاربر.

با `concurrent_updates(True)` ساده، دو پیامِ پشت‌سرهمِ یه کاربر هم‌زمان
اجرا می‌شن (ترتیبِ رله به‌هم می‌خوره، دکمه‌ی دوبار-زده‌شده دوبار سکه کم
می‌کنه). اینجا هر آپدیت قبل از اجرا قفلِ کاربرِ خودش رو می‌گیره، و اگه
کاربر توی چتِ ۱به۱ باشه، قفلِ طرفِ مقابل رو هم (به ترتیبِ صعودیِ آی‌دی،
برای جلوگیری از deadlock). پس:

- آپدیت‌های یک کاربر همیشه پشتِ‌سرهم و به ترتیبِ رسیدن اجرا می‌شن؛
- «پایانِ چت» هم‌زمانِ دو طرف (هر دو /stop بزنن) دوبار refund/پایان نمی‌ده؛
- کاربرهای نامرتبط همدیگه رو منتظر نمی‌ذارن (مثلاً بررسیِ کندِ یه نفر).
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Optional

from telegram.ext import SimpleUpdateProcessor

logger = logging.getLogger(__name__)

PartnerLookup = Callable[[int], Awaitable[Optional[int]]]


class PerUserUpdateProcessor(SimpleUpdateProcessor):
    def __init__(
        self,
        max_concurrent_updates: int = 128,
        partner_lookup: Optional[PartnerLookup] = None,
        max_pending_per_user: int = 30,
    ) -> None:
        super().__init__(max_concurrent_updates)
        self._partner_lookup = partner_lookup
        self._max_pending = max_pending_per_user
        self._locks: dict[int, list] = {}  # user_id -> [Lock, refcount]
        self._pending: dict[int, int] = {}  # user_id -> آپدیت‌های در-انتظار/در-حالِ-اجرا

    @asynccontextmanager
    async def _hold(self, user_ids: list[int]):
        ids = sorted(set(user_ids))
        entries = []
        for uid in ids:
            entry = self._locks.setdefault(uid, [asyncio.Lock(), 0])
            entry[1] += 1
            entries.append((uid, entry))
        acquired = []
        try:
            for _, entry in entries:
                await entry[0].acquire()
                acquired.append(entry)
            yield
        finally:
            for entry in acquired:
                entry[0].release()
            for uid, entry in entries:
                entry[1] -= 1
                if entry[1] == 0 and self._locks.get(uid) is entry:
                    del self._locks[uid]

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        user = getattr(update, "effective_user", None)
        if user is None:
            await coroutine
            return
        uid = user.id

        # یه کاربرِ اسپمر نباید همه‌ی slotها رو با آپدیت‌های منتظرِ قفلش اشغال کنه
        if self._pending.get(uid, 0) >= self._max_pending:
            logger.warning("آپدیتِ اضافه‌ی user_id=%s دور انداخته شد (صفِ پردازشش پره).", uid)
            close = getattr(coroutine, "close", None)
            if close is not None:
                close()
            return

        self._pending[uid] = self._pending.get(uid, 0) + 1
        try:
            ids = [uid]
            if self._partner_lookup is not None:
                try:
                    partner_id = await self._partner_lookup(uid)
                except Exception:
                    logger.exception("خطا در پیدا کردنِ partner برای قفلِ آپدیت.")
                    partner_id = None
                if partner_id is not None:
                    ids.append(partner_id)
            async with self._hold(ids):
                await coroutine
        finally:
            left = self._pending.get(uid, 1) - 1
            if left <= 0:
                self._pending.pop(uid, None)
            else:
                self._pending[uid] = left
