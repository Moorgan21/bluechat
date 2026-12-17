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

"""پردازشِ هم‌زمانِ آپدیت‌ها، با حفظِ ترتیب.

هر آپدیت دو مرحله قفل می‌گیره:

1. قفلِ «ترتیب»ِ خودِ کاربر، که تا آخرِ کار نگه داشته می‌شه. پس آپدیت‌های
   یه کاربر همیشه پشتِ‌سرهم و به ترتیبِ رسیدن اجرا می‌شن.
2. قفلِ «منابع»: خودِ کاربر، طرفِ چتِ ۱به۱‌ش و اتاقش. پس پیام‌های یه چت
   یا یه اتاق هم‌زمان با هم (و با پایان/اخراج/حذف) اجرا نمی‌شن. بعد از
   گرفتنِ قفل‌ها وضعیت دوباره خونده می‌شه؛ اگه توی مدتِ انتظار طرف یا
   اتاق عوض شده بود، رها و دوباره گرفته می‌شه. قفلِ ترتیب دست‌نخورده
   می‌مونه، پس نوبتِ کاربر به‌هم نمی‌خوره.

قفل‌های منابع همیشه به یه ترتیبِ ثابت گرفته می‌شن و قفلِ ترتیب هیچ‌وقت
وسطِ نگه‌داشتنِ اون‌ها گرفته نمی‌شه، پس deadlock پیش نمیاد.

این قفل‌ها برای *ترتیب*ه، نه درستیِ داده: jobها و worker.py ازشون رد
نمی‌شن. جفت‌شدن، پایانِ چت و بازگشتِ سکه توی redis_client اتمیک‌ان.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Optional

from telegram.ext import SimpleUpdateProcessor

logger = logging.getLogger(__name__)

Lookup = Callable[[int], Awaitable[Optional[int]]]
MAX_RELOCK_ATTEMPTS = 3


class PerUserUpdateProcessor(SimpleUpdateProcessor):
    def __init__(
        self,
        max_concurrent_updates: int = 128,
        partner_lookup: Optional[Lookup] = None,
        max_pending_per_user: int = 30,
        room_lookup: Optional[Lookup] = None,
    ) -> None:
        super().__init__(max_concurrent_updates)
        self._partner_lookup = partner_lookup
        self._room_lookup = room_lookup
        self._max_pending = max_pending_per_user
        self._locks: dict[tuple[str, int], list] = {}  # key -> [Lock, refcount]
        self._pending: dict[int, int] = {}  # user_id -> آپدیت‌های در-انتظار/در-حالِ-اجرا

    @asynccontextmanager
    async def _hold(self, keys: set[tuple[str, int]]):
        entries = []
        for key in sorted(keys):
            entry = self._locks.setdefault(key, [asyncio.Lock(), 0])
            entry[1] += 1
            entries.append((key, entry))
        acquired = []
        try:
            for _, entry in entries:
                await entry[0].acquire()
                acquired.append(entry)
            yield
        finally:
            for entry in acquired:
                entry[0].release()
            for key, entry in entries:
                entry[1] -= 1
                if entry[1] == 0 and self._locks.get(key) is entry:
                    del self._locks[key]

    async def _resource_keys(self, uid: int) -> set[tuple[str, int]]:
        keys = {("user", uid)}
        for kind, lookup in (("user", self._partner_lookup), ("room", self._room_lookup)):
            if lookup is None:
                continue
            try:
                found = await lookup(uid)
            except Exception:
                logger.exception("خطا در پیدا کردنِ %s برای قفلِ آپدیت.", kind)
                continue
            if found is not None:
                keys.add((kind, found))
        return keys

    async def _run_locked(self, uid: int, coroutine: Awaitable[Any]) -> None:
        keys = await self._resource_keys(uid)
        for attempt in range(1, MAX_RELOCK_ATTEMPTS + 1):
            async with self._hold(keys):
                current = await self._resource_keys(uid)
                if current <= keys or attempt == MAX_RELOCK_ATTEMPTS:
                    await coroutine
                    return
            keys = current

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
            async with self._hold({("order", uid)}):
                await self._run_locked(uid, coroutine)
        finally:
            left = self._pending.get(uid, 1) - 1
            if left <= 0:
                self._pending.pop(uid, None)
            else:
                self._pending[uid] = left
