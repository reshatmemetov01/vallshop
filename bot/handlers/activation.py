"""Активация заранее оплаченных кодов (Robux через гейм-пасс).

Флоу: кнопка «Активировать Код» → ввод кода → подтверждение создания пасса →
ввод ника → ввод Place ID → заявка админу с
авто-отчётом Roblox и кнопками ✅/❌. Оплаты в этой ветке нет.
"""

from __future__ import annotations

import asyncio
import logging
import re
from html import escape

from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import roblox

from ..config import BotConfig
from ..db import Database
from ..db.models import ActivationRequest, HEAD_MERCHANT_ID, Order
from ..services import settings, gamepass
from ..services import activation as act
from ..services import menu as menu_service
from ..ui import render
from .. import keyboards as kb
from .. import texts

log = logging.getLogger("vallshop.activation")
router = Router()

_NOPREV = LinkPreviewOptions(is_disabled=True)
_CODE_RE = re.compile(r"\d{3}-\d{3}-\d{3}")


class ActivateFlow(StatesGroup):
    code = State()
    confirm_pass = State()
    nickname = State()
    place_id = State()


_PLACE_PHOTO = "activation_place_photo"
_PLACE_RE = re.compile(
    r"(?:(?:https?://)?(?:www\.)?roblox\.com/games/([1-9][0-9]{0,19})(?:[/?#]\S*)?|([1-9][0-9]{0,19}))",
    re.IGNORECASE,
)


@router.message(Command("place_photo"))
async def save_place_photo(message: Message, db: Database, config: BotConfig) -> None:
    if not config.is_admin(message.from_user.id):
        await message.answer("Нет доступа")
        return
    if not message.photo:
        await message.answer("Отправьте фото с подписью /place_photo")
        return
    async with db.session() as session:
        await settings.set(session, _PLACE_PHOTO, message.photo[-1].file_id)
        await session.commit()
    await message.answer("✅ Фото для инструкции Place ID сохранено.")


def _b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _cancel_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(_b("⬅️ Отмена", "act_cancel"))
    return b.as_markup()


def _admin_decision_kb(rid: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(_b("✅ Успешно", f"aok:{rid}"), _b("❌ Ошибка", f"aerr:{rid}"))
    return b.as_markup()


def _reasons_kb(rid: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for i, (short, _tpl) in enumerate(texts.GAMEPASS_REASONS):
        b.row(_b(f"❌ {short}", f"ar:{i}:{rid}"))
    b.row(_b("⬅️ Назад", f"aback:{rid}"))
    return b.as_markup()


# ── Пользовательский флоу ────────────────────────────────────────────────────
@router.callback_query(F.data == "activate")
async def cb_activate(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(ActivateFlow.code)
    await call.message.answer(texts.ACT_ASK_CODE, reply_markup=_cancel_kb())
    await call.answer()


@router.callback_query(F.data == "act_cancel")
async def cb_act_cancel(
    call: CallbackQuery, config: BotConfig, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    await state.clear()
    is_admin = config.is_admin(call.from_user.id)
    await render(call, banner="main", caption=menu_service.caption("main", texts.START, merchant_id), reply_markup=kb.main_menu_kb(is_admin, merchant_id=merchant_id))
    await call.answer("Отменено")


@router.message(ActivateFlow.code)
async def msg_code(message: Message, db: Database, state: FSMContext) -> None:
    code = (message.text or "").strip()
    if not _CODE_RE.fullmatch(code):
        await message.answer(texts.ACT_BAD_FORMAT, reply_markup=_cancel_kb())
        return
    async with db.session() as s:
        c = await act.find_code(s, code)
        if not c:
            await state.clear()
            await message.answer(texts.ACT_NOT_FOUND)
            return
        if c.status == "used":
            await state.clear()
            await message.answer(texts.ACT_USED)
            return
        product = c.product
        instruction = c.instruction or "—"
    expected = roblox.expected_gamepass_price(roblox.parse_robux_amount(product))
    price_line = texts.ACT_PRICE_LINE.format(price=expected) if expected else ""
    await state.update_data(code=code, product=product)
    await state.set_state(ActivateFlow.confirm_pass)
    b = InlineKeyboardBuilder()
    b.row(_b("✅ Гейм Пасс Создан", "act_passdone"))
    b.row(_b("⬅️ Отмена", "act_cancel"))
    await message.answer(
        texts.ACT_CODE_FOUND.format(
            product=product, instruction=instruction, price_line=price_line
        ),
        reply_markup=b.as_markup(), link_preview_options=_NOPREV,
    )


@router.callback_query(ActivateFlow.confirm_pass, F.data == "act_passdone")
async def cb_passdone(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ActivateFlow.nickname)
    await call.message.answer(
        texts.ACT_ASK_NICK, reply_markup=_cancel_kb(), link_preview_options=_NOPREV
    )
    await call.answer()


@router.message(ActivateFlow.nickname)
async def msg_nick(
    message: Message, db: Database, config: BotConfig, state: FSMContext
) -> None:
    nick = (message.text or "").strip()
    if not nick or len(nick) > 128:
        await message.answer("Пришлите ник.", reply_markup=_cancel_kb())
        return

    await state.update_data(nickname=nick)
    await state.set_state(ActivateFlow.place_id)
    async with db.session() as session:
        photo = await settings.get(session, _PLACE_PHOTO)
    if photo:
        try:
            await message.answer_photo(photo, caption=texts.ACT_ASK_PLACE, reply_markup=_cancel_kb())
            return
        except TelegramBadRequest:
            log.warning("Фото Place ID недоступно, отправляем текст")
    await message.answer(texts.ACT_ASK_PLACE, reply_markup=_cancel_kb())


@router.message(ActivateFlow.place_id)
async def msg_place_id(
    message: Message, db: Database, config: BotConfig, state: FSMContext
) -> None:
    match = _PLACE_RE.fullmatch((message.text or "").strip())
    if not match:
        await message.answer("Пришлите Place ID цифрами или ссылку вида "
                             "https://www.roblox.com/games/123456789", reply_markup=_cancel_kb())
        return
    place_id = match.group(1) or match.group(2)
    data = await state.get_data()
    nick = data["nickname"]
    code = data.get("code")
    product = data.get("product")
    user_id = message.from_user.id
    username = f"@{message.from_user.username}" if message.from_user.username else "—"

    async with db.session() as s:
        oid = data.get("gp_order")
        if oid:
            order = await s.get(Order, oid)
            if not gamepass.ready(order) or order.user_id != user_id:
                await state.clear()
                await message.answer("Заказ недоступен для активации.")
                return
            robux = order.quantity
            product = f"{robux} Robux · Game Pass"
            code = ""  # связь с заказом через номер заявки, без складского кода
        else:
            c = await act.find_code(s, code)
            if not c or c.status == "used":
                await state.clear()
                await message.answer(texts.ACT_USED)
                return
            await act.mark_used(s, code, user_id)
            robux = roblox.parse_robux_amount(product)
        expected = roblox.expected_gamepass_price(robux)
        req = await act.create_request(
            s, code=code, product=product, user_id=user_id, username=username,
            nickname=nick, place_id=place_id, expected_price=expected, actual_price=None,
        )
        if oid and not await gamepass.submit(s, oid, user_id, req.id):
            await s.rollback()
            await state.clear()
            await message.answer("Эта заявка уже обработана или на проверке.")
            return
        rid = req.id
        await s.commit()

    await state.clear()
    if oid:
        reference = f"🧾 Заказ №{oid} · {texts.rub(order.price_usd * robux)}"
        await message.answer(f"♻️ Заказ №{oid} на проверке · {product}\n"
                             f"Ник: {escape(nick)} · Place ID: {place_id}")
    else:
        reference = f"🔑 Код: <code>{code}</code>"
        await message.answer(texts.ACT_SUBMITTED.format(
            nickname=escape(nick), product=escape(product), code=code, place_id=place_id))

    # Авто-отчёт Roblox (может занять несколько секунд) → затем уведомление админам.
    try:
        report, _uid, actual = await asyncio.to_thread(
            roblox.build_gamepass_report, nick, expected, robux, start_place_id=place_id
        )
    except Exception:  # noqa: BLE001
        report, actual = "⚠️ Не удалось получить данные Roblox (проверьте вручную).", None

    if actual is not None:
        async with db.session() as s:
            r = await s.get(ActivationRequest, rid)
            if r:
                r.actual_price = actual
                await s.commit()

    admin_text = (
        "📢 <b>Новая заявка на активацию!</b>\n\n"
        f"👤 {escape(message.from_user.full_name)}\n"
        f"💬 {username}\n"
        f"🆔 ID: {user_id}\n\n"
        f"{reference}\n"
        f"📦 Товар: {escape(product)}\n"
        f"🎮 Ник: {escape(nick)}\n"
        f'📍 Place ID: <a href="https://www.roblox.com/games/{place_id}">{place_id}</a>\n\n'
        f"{escape(report)}"
    )
    if len(admin_text) > 4000:
        admin_text = admin_text[:3950] + "\n\n… (обрезано)"

    delivered = False
    for admin_id in config.admin_ids:
        try:
            await message.bot.send_message(
                admin_id, admin_text, reply_markup=_admin_decision_kb(rid),
                link_preview_options=_NOPREV,
            )
            delivered = True
        except Exception:  # noqa: BLE001
            log.warning("Не удалось отправить заявку админу %s", admin_id)
    if oid and not delivered:
        async with db.session() as s:
            if await gamepass.decide(s, req, False):
                await act.decide_request(s, rid, "rejected")
                await s.commit()
                await message.answer("Не удалось передать заявку. Оплата сохранена. "
                                     "Попробуйте позже через «Мои заказы».")


# ── Решение админа ───────────────────────────────────────────────────────────
@router.callback_query(F.data.startswith("aerr:"))
async def cb_admin_err(call: CallbackQuery, config: BotConfig) -> None:
    if not config.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    rid = int(call.data.split(":", 1)[1])
    await call.message.edit_reply_markup(reply_markup=_reasons_kb(rid))
    await call.answer("Выберите причину")


@router.callback_query(F.data.startswith("aback:"))
async def cb_admin_back(call: CallbackQuery, config: BotConfig) -> None:
    if not config.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    rid = int(call.data.split(":", 1)[1])
    await call.message.edit_reply_markup(reply_markup=_admin_decision_kb(rid))
    await call.answer()


@router.callback_query(F.data.startswith("aok:"))
async def cb_admin_ok(call: CallbackQuery, db: Database, config: BotConfig) -> None:
    if not config.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    rid = int(call.data.split(":", 1)[1])
    async with db.session() as s:
        req = await act.get_request(s, rid)
        if not req:
            await call.answer("Заявка не найдена", show_alert=True)
            return
        uid = req.user_id
        custom = not req.code
        if custom and not await gamepass.decide(s, req, True):
            await call.answer("Заказ уже обработан", show_alert=True)
            return
        await act.decide_request(s, rid, "approved")
        await s.commit()
    try:
        success = texts.GAMEPASS_OK_TEXT
        if custom:
            success = success.replace("активации кода", "выполнения заказа")
        await call.bot.send_message(uid, success, link_preview_options=_NOPREV)
    except Exception as e:  # noqa: BLE001
        await call.answer(f"Не отправлено пользователю: {e}", show_alert=True)
        return
    await call.message.edit_text(
        (call.message.text or "") + "\n\n✅ ОДОБРЕНО — пользователю отправлено уведомление.",
        link_preview_options=_NOPREV,
    )
    await call.answer("✅ Одобрено")


@router.callback_query(F.data.startswith("ar:"))
async def cb_admin_reason(call: CallbackQuery, db: Database, config: BotConfig) -> None:
    if not config.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    _, idx_s, rid_s = call.data.split(":")
    idx, rid = int(idx_s), int(rid_s)
    short, template = texts.GAMEPASS_REASONS[idx]
    async with db.session() as s:
        req = await act.get_request(s, rid)
        if not req:
            await call.answer("Заявка не найдена", show_alert=True)
            return
        uid = req.user_id
        code = req.code
        expected = req.expected_price
        actual = req.actual_price
        user_text = template.format(
            expected=expected if expected is not None else "нужную",
            actual=actual if actual is not None else "—",
        )
        retry = None
        if code:
            await act.set_free(s, code)
        else:
            oid = await gamepass.decide(s, req, False)
            if not oid:
                await call.answer("Заказ уже обработан", show_alert=True)
                return
            user_text = user_text.replace("активируйте код повторно", "отправьте заявку повторно")
            retry = InlineKeyboardMarkup(inline_keyboard=[
                [_b(f"Исправить заказ №{oid}", f"gpresume:{oid}")]])
        await act.decide_request(s, rid, "rejected")
        req.reason = user_text       # сохранить причину — показывается клиенту (в т.ч. на сайте)
        await s.commit()
    try:
        await call.bot.send_message(uid, user_text, reply_markup=retry, link_preview_options=_NOPREV)
    except Exception as e:  # noqa: BLE001
        await call.answer(f"Не отправлено пользователю: {e}", show_alert=True)
        return
    await call.message.edit_text(
        (call.message.text or "") + f"\n\n❌ ОТКЛОНЕНО ({short}). " +
        ("Код возвращён в свободные." if code else "Доступна повторная заявка."),
        link_preview_options=_NOPREV,
    )
    await call.answer("❌ Отклонено")
