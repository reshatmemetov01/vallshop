"""Покупка произвольного количества Robux в головном боте."""
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.exc import IntegrityError

from .. import texts
from ..config import BotConfig
from ..db import Database
from ..db.models import HEAD_MERCHANT_ID, Order
from ..services import balance, gamepass, orders
from . import buynow
from .activation import ActivateFlow, _cancel_kb

router = Router()


class Purchase(StatesGroup):
    quantity = State()
    confirm = State()


@router.callback_query(F.data.startswith("gpqty:"))
async def ask(call: CallbackQuery, db: Database, state: FSMContext):
    pid = int(call.data.split(":")[1])
    async with db.session() as session:
        price = await gamepass.rate(session)
        bounds = await gamepass.limits(session, pid)
        if not bounds or not await gamepass.variant_for(session, pid):
            await call.answer("Товар недоступен", show_alert=True)
            return
    await state.set_data({"gp_pid": pid})
    await state.set_state(Purchase.quantity)
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Назад", callback_data=f"prod:{pid}")
    await call.message.answer(
        f"Введите количество Robux от {bounds[0]} до {bounds[1]}.\n"
        f"1 Robux = {texts.rub(price)}. После оплаты создайте Game Pass для получения Robux.",
        reply_markup=kb.as_markup())
    await call.answer()


@router.message(Purchase.quantity)
async def quote(message: Message, db: Database, state: FSMContext):
    pid = (await state.get_data())["gp_pid"]
    raw = (message.text or "").strip()
    qty = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 10 else 0
    async with db.session() as session:
        price = await gamepass.rate(session)
        bounds = await gamepass.limits(session, pid)
        if not bounds:
            await state.clear()
            await message.answer("Товар недоступен")
            return
        if not bounds[0] <= qty <= bounds[1]:
            await message.answer(f"Введите целое число от {bounds[0]} до {bounds[1]}.")
            return
        funds = await balance.get_balance(session, message.from_user.id)
    ref = orders.new_client_ref()
    await state.update_data(gp_qty=qty, gp_ref=ref, gp_price=str(price))
    await state.set_state(Purchase.confirm)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Оплатить", callback_data=f"gppay:{ref}")
    kb.button(text="✏️ Изменить", callback_data=f"gpqty:{pid}")
    kb.button(text="⬅️ Назад", callback_data=f"prod:{pid}")
    kb.adjust(1)
    await message.answer(
        f"🎮 <b>Game Pass · {qty} Robux</b>\nК оплате {texts.rub(price * qty)}\n"
        f"Баланс {texts.rub(funds)}\nПосле оплаты откроется активация без кода.",
        reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("gppay:"))
async def pay(call: CallbackQuery, db: Database, state: FSMContext, config: BotConfig):
    data = await state.get_data()
    ref = call.data.split(":")[1]
    if await state.get_state() != Purchase.confirm.state or data.get("gp_ref") != ref or "gp_price" not in data:
        await call.answer("Подтверждение устарело. Проверьте заказы в профиле.", show_alert=True)
        return
    price = gamepass.parse_rate(data["gp_price"])
    qty, uid = data["gp_qty"], call.from_user.id
    async with db.session() as session:
        variant = await gamepass.variant_for(session, data["gp_pid"])
        if not variant:
            await call.answer("Товар недоступен", show_alert=True)
            return
        vid = variant.id
        try:
            await orders.ensure_user(session, uid, call.from_user.username, call.from_user.full_name)
            order = await gamepass.purchase(session, uid, variant, qty, ref, quoted=price)
            await session.commit()
        except orders.InsufficientBalance:
            await session.rollback()
            await state.clear()
            await buynow.offer(call, db, config, state, variant_id=vid, unit_price=price,
                               owner_price=price, qty=qty, user_id=uid,
                               merchant_id=HEAD_MERCHANT_ID, title=f"Game Pass · {qty} Robux",
                               fields={"gp_ref": ref})
            return
        except ValueError as exc:
            await call.answer(str(exc), show_alert=True)
            return
        except IntegrityError:
            await session.rollback()
            await call.answer("Проверьте заказ в профиле.", show_alert=True)
            return
    await state.clear()
    await call.answer()
    await gamepass.instructions(call.bot, uid, order)


@router.callback_query(F.data.startswith("gpstart:"))
async def start(call: CallbackQuery, db: Database, state: FSMContext):
    oid = int(call.data.split(":")[1])
    async with db.session() as session:
        order = await session.get(Order, oid)
        if not gamepass.ready(order) or order.user_id != call.from_user.id or order.merchant_id != HEAD_MERCHANT_ID:
            await call.answer("Заказ недоступен для активации", show_alert=True)
            return
    await state.set_data({"gp_order": oid})
    await state.set_state(ActivateFlow.nickname)
    await call.message.answer(f"Заказ №{oid} · {order.quantity} Robux\n{texts.ACT_ASK_NICK}",
                              reply_markup=_cancel_kb())
    await call.answer()


@router.callback_query(F.data.startswith("gpresume:"))
async def resume(call: CallbackQuery, db: Database):
    oid = int(call.data.split(":")[1])
    async with db.session() as session:
        order = await session.get(Order, oid)
        if not gamepass.ready(order) or order.user_id != call.from_user.id:
            await call.answer("Активация недоступна", show_alert=True)
            return
    await gamepass.instructions(call.bot, call.from_user.id, order)
    await call.answer()
