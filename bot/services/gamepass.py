"""Оплаченные заказы Game Pass в головном боте. К складским кодам не обращаемся."""
import re
from decimal import Decimal

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select, update

import roblox
from ..db.models import HEAD_MERCHANT_ID, Order, OrderStatus, Product, Variant
from ..texts import rub
from . import balance, referral, settings
from .orders import InsufficientBalance

SOURCE = "robux_custom"
PRICE = Decimal("0.75")
DEFAULT_LIMITS = (30, 5000)
RETRY = "retry"


RATE_KEY = "robux_unit_price"


async def rate(session):
    return Decimal(await settings.get(session, RATE_KEY) or PRICE)


def parse_rate(raw):
    raw = raw.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", raw) or Decimal(raw) <= 0:
        raise ValueError("Введите положительную цену с точностью до копейки, например 0,75.")
    return Decimal(raw)


def pack_amount(title):
    # Не угадываем сумму для «100 + 50», цен и других неоднозначных названий.
    numbers = re.findall(r"[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+|[0-9]+", title)
    if len(numbers) == 1 and len(numbers[0]) <= 14:
        return int("".join(numbers[0].split())) or None
    return None


async def linked_products(session):
    return list(await session.scalars(select(Product).join(Variant).where(
        Variant.source == SOURCE).distinct().order_by(Product.title)))


async def reprice(session, price, pid=None):
    if price <= 0 or price != price.quantize(Decimal("0.01")):
        raise ValueError("Некорректная цена Robux.")
    linked = select(Variant.product_id).where(Variant.source == SOURCE)
    query = select(Variant).where(Variant.product_id.in_(linked),
                                  Variant.source.in_(("stock", "liogames")))
    if pid is not None:
        query = query.where(Variant.product_id == pid)
    count, skipped = 0, []
    for pack in await session.scalars(query):
        amount = pack_amount(pack.title)
        if not amount:
            skipped.append(pack.title)
            continue
        if price * amount >= 10**10:
            raise ValueError("Итоговая цена номинала слишком велика.")
        pack.price_rub = price * amount
        pack.price_mode = "robux"
        count += 1
    return count, skipped


async def set_rate(session, price):
    result = await reprice(session, price)
    await settings.set(session, RATE_KEY, str(price))
    return result


async def sync_product(session, pid):
    saved = await settings.get(session, RATE_KEY)
    if saved:
        await session.flush()
        await reprice(session, Decimal(saved), pid)


async def limits(session, pid):
    value = await settings.get(session, f"gamepass_{pid}")
    if value:
        lo, hi = map(int, value.split())
        return lo, hi
    return None


async def configure(session, pid, bounds):
    product = await session.get(Product, pid)
    if not product:
        raise ValueError("Товар не найден")
    value = None
    if bounds:
        lo, hi = bounds
        if not 1 <= lo <= hi <= 2147483647:
            raise ValueError("Укажите положительные лимиты от меньшего к большему.")
        value = f"{lo} {hi}"
        # Техническая запись для FK заказа, недоступна через обычную витрину.
        if not await session.scalar(select(Variant.id).where(
                Variant.product_id == pid, Variant.source == SOURCE)):
            minimum = await session.scalar(select(func.min(Variant.liog_variation_id)).where(Variant.product_id == pid))
            session.add(Variant(product_id=pid, title="Robux · Game Pass", source=SOURCE,
                                liog_product_id=0, liog_variation_id=min(0, minimum or 0) - 1, is_active=False))
    await settings.set(session, f"gamepass_{pid}", value)
    if bounds:
        await sync_product(session, pid)


async def variant_for(session, pid):
    return await session.scalar(select(Variant).join(Product).where(
        Variant.product_id == pid, Variant.source == SOURCE, Product.is_active.is_(True)))


async def purchase(session, uid, variant, qty, ref, *, quoted=None, paid_intent=False):
    bounds = await limits(session, variant.product_id)
    if (variant.source != SOURCE or not bounds or not bounds[0] <= qty <= bounds[1]
            or not await variant_for(session, variant.product_id)):
        raise ValueError("Условия покупки изменились. Откройте товар заново.")
    price = await rate(session)
    if paid_intent:
        # Сумма уже выставленного счёта зафиксирована в TopUp.buy_json.
        price = parse_rate(str(quoted))
    elif quoted is not None and price != quoted:
        raise ValueError("Цена Robux изменилась. Выберите количество заново.")
    order = Order(user_id=uid, merchant_id=HEAD_MERCHANT_ID, client_ref=ref,
                  variant_id=variant.id, price_usd=price, quantity=qty,
                  supplier=SOURCE, status=OrderStatus.PAID)
    # Уникальный client_ref блокирует повторную оплату одного подтверждения.
    session.add(order)
    await session.flush()
    if not await balance.try_debit(session, uid, price * qty):
        raise InsufficientBalance()
    return order


def ready(order):
    return (order and order.supplier == SOURCE and order.status == OrderStatus.PAID
            and order.supplier_order_id in (None, RETRY))


def status(order):
    if order.status == OrderStatus.COMPLETED:
        return "✅ Выполнено"
    if order.status == OrderStatus.REFUNDED:
        return "↩️ Возврат"
    if order.supplier_order_id == RETRY:
        return "🟠 Требует исправления"
    return "🟡 Ожидает активации" if ready(order) else "🔵 На проверке"


async def submit(session, oid, uid, rid):
    # Пока заявка рассматривается, у заказа только один активный номер заявки.
    result = await session.execute(update(Order).where(
        Order.id == oid, Order.user_id == uid, Order.merchant_id == HEAD_MERCHANT_ID,
        Order.supplier == SOURCE, Order.status == OrderStatus.PAID,
        Order.supplier_order_id.is_(None) | (Order.supplier_order_id == RETRY)
    ).values(supplier_order_id=str(rid)))
    return result.rowcount == 1


async def decide(session, req, approved):
    values = {"status": OrderStatus.COMPLETED} if approved else {"supplier_order_id": RETRY}
    oid = await session.scalar(update(Order).where(
        Order.supplier == SOURCE, Order.status == OrderStatus.PAID,
        Order.supplier_order_id == str(req.id), Order.user_id == req.user_id,
        Order.merchant_id == HEAD_MERCHANT_ID,
    ).values(**values).returning(Order.id))
    if oid and approved:
        await referral.accrue_for_order(session, await session.get(Order, oid))
    return oid


async def instructions(bot, uid, order):
    if not ready(order):
        return
    price = roblox.expected_gamepass_price(order.quantity)
    await bot.send_message(uid, (
        f"✅ <b>Заказ №{order.id} оплачен</b> · {rub(order.price_usd * order.quantity)}\n"
        f"Вы получите <b>{order.quantity} Robux</b>.\n\n"
        "В Roblox Create откройте свою игру → Monetization → Passes. "
        "Создайте Game Pass, откройте Sales и включите продажу.\n"
        f"Установите цену <b>{price} R$</b> с учётом комиссии Roblox. "
        "Отключите Regional Pricing и сохраните изменения.\n\n"
        "Продолжить можно в профиле в разделе заказов."
    ), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Гейм Пасс создан", callback_data=f"gpstart:{order.id}")],
        [InlineKeyboardButton(text="🕐 Активировать позже", callback_data="myorders")],
    ]))
