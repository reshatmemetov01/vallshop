"""Пользовательские хендлеры: каталог и покупка с баланса (с количеством).

Все экраны — фото-баннер с подписью и inline-кнопками (см. bot.ui).
"""

from __future__ import annotations

import asyncio
import json
import re
from decimal import Decimal

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    LinkPreviewOptions,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ..config import BotConfig
from ..db import Database
from ..services import catalog as catalog_service
from ..services import mcatalog as mcatalog_service
from ..services import channel as channel_service
from ..services import menu as menu_service
from ..services import merchants as merchants_service
from ..services import mprice as mprice_service
from ..services import ratetext as ratetext_service
from ..services import notify as notify_service
from ..services import referral as referral_service
from ..services import orders as order_service
from ..services import smm as smm_service
from ..services import smm_panels
from ..services import stars as stars_service
from ..services import steam as steam_service
from ..services import stock as stock_service
from ..services.balance import get_balance
from ..services.orders import InsufficientBalance, OutOfStock, SupplierError
from ..services.pricing import price_rub_value
from ..db.models import HEAD_MERCHANT_ID, OrderStatus
from fazercard import FazerCardClient
from socproof import SocProofClient
from ..ui import render
from . import buynow as buynow_ui
from .. import keyboards as kb
from .. import texts

router = Router()

MAX_QTY_CAP = 50  # верхний предел количества за одну покупку


def _owner_price(variant, config: BotConfig) -> Decimal:
    """Цена владельца (₽). Общий расчёт для бота и сайта (SMM — за 1000)."""
    from ..services.pricing import owner_price_rub
    return owner_price_rub(variant, config.default_markup_percent)


async def _client_price(session, merchant_id: int, variant, config: BotConfig) -> Decimal:
    """Цена для клиента текущего магазина (для головного — цена владельца).

    Поверх цены владельца накладывается ценовой слой мерчанта (наценка/фикс +
    стоп-лосс). Для головного возвращает цену владельца. SMM — цена за 1000.
    """
    owner = _owner_price(variant, config)
    return await mprice_service.client_price(session, merchant_id, variant.id, owner)


class BuyFlow(StatesGroup):
    """Покупка топапа FazerCard: пошаговый сбор данных игрока."""
    collecting = State()
    confirming = State()


class SteamFlow(StatesGroup):
    """Пополнение Steam по логину: логин → валюта → сумма → подтверждение."""
    login = State()
    currency = State()
    amount = State()
    confirming = State()


class StarsFlow(StatesGroup):
    """Telegram Звёзды: пакет/количество → получатель (себе/другому) → подтверждение."""
    menu = State()
    quantity = State()
    username = State()
    confirming = State()


class SmmFlow(StatesGroup):
    """SMM-услуга soc-proof: количество → ссылка → подтверждение."""
    quantity = State()
    link = State()
    confirming = State()


async def _set_menu_keyboard(message: Message) -> None:
    """Выставить постоянную нижнюю кнопку «🏠 Меню».

    Reply-клавиатура живёт на сообщении-носителе: если его удалить, кнопка
    пропадёт. Поэтому носитель НЕ удаляем — он несёт короткую подсказку, а
    баннер меню отправляется следующим и становится последним на экране.
    """
    try:
        await message.answer(texts.MENU_KB_HINT, reply_markup=kb.persistent_menu_kb())
    except Exception:  # noqa: BLE001
        pass


@router.message(CommandStart())
async def cmd_start(
    message: Message, db: Database, config: BotConfig, state: FSMContext,
    command: CommandObject = None, merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    await state.clear()
    ref_id = referral_service.parse_ref_payload(command.args if command else None)
    async with db.session() as session:
        from ..services.users import get_user
        is_new = await get_user(session, message.from_user.id, merchant_id) is None
        user = await order_service.ensure_user(
            session,
            user_id=message.from_user.id,
            username=message.from_user.username,
            full_name=message.from_user.full_name,
            merchant_id=merchant_id,
        )
        # Привязываем пригласившего только для новых пользователей.
        if is_new and ref_id:
            await referral_service.bind_referral(session, user, ref_id)
        await session.commit()
    await _set_menu_keyboard(message)
    is_admin = config.is_admin(message.from_user.id)
    is_madmin = await merchants_service.admin_merchant(db, message.from_user.id, merchant_id) is not None
    await render(message, banner="main", caption=menu_service.caption("main", texts.START, merchant_id), reply_markup=kb.main_menu_kb(is_admin, is_madmin, merchant_id))
    # Мягкий режим канала: показать ссылку один раз (если подписка НЕ обязательна).
    cfg = channel_service.config(merchant_id)
    if cfg.get("url") and not cfg.get("required"):
        async with db.session() as session:
            from ..services.users import get_user
            u = await get_user(session, message.from_user.id, merchant_id)
            show = u is not None and not u.channel_notified
            if show:
                u.channel_notified = True
                await session.commit()
        if show:
            b = InlineKeyboardBuilder().row(kb._b("📢 Наш канал", url=cfg["url"]))
            await message.answer(
                "📢 Подпишитесь на наш канал — новинки, акции и бонусы!",
                reply_markup=b.as_markup(),
            )


@router.message(Command("menu"))
async def cmd_menu(
    message: Message, db: Database, config: BotConfig, merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    await _set_menu_keyboard(message)
    is_admin = config.is_admin(message.from_user.id)
    is_madmin = await merchants_service.admin_merchant(db, message.from_user.id, merchant_id) is not None
    await render(message, banner="main", caption=menu_service.caption("main", texts.START, merchant_id), reply_markup=kb.main_menu_kb(is_admin, is_madmin, merchant_id))


@router.message(F.text == "🛍 Каталог")
async def msg_catalog(
    message: Message, db: Database, merchant_id: int = HEAD_MERCHANT_ID
) -> None:
    async with db.session() as session:
        products = await catalog_service.list_products(
            session, exclude_head_only=merchant_id != HEAD_MERCHANT_ID
        )
        ov = await mcatalog_service.overrides_map(
            session, merchant_id, mcatalog_service.PRODUCT, [p.id for p in products]
        )
    caption = menu_service.caption("catalog", texts.CHOOSE_PRODUCT, merchant_id) if products else texts.CATALOG_EMPTY
    await render(message, banner="catalog", caption=caption,
                 reply_markup=kb.products_kb(products, columns=2, overrides=ov))


@router.callback_query(F.data == "menu")
async def cb_menu(
    call: CallbackQuery, db: Database, config: BotConfig, merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    is_admin = config.is_admin(call.from_user.id)
    is_madmin = await merchants_service.admin_merchant(db, call.from_user.id, merchant_id) is not None
    await render(call, banner="main", caption=menu_service.caption("main", texts.START, merchant_id), reply_markup=kb.main_menu_kb(is_admin, is_madmin, merchant_id))
    await call.answer()


@router.callback_query(F.data == "noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer()


@router.callback_query(F.data == "faq")
async def cb_faq(
    call: CallbackQuery, db: Database, config: BotConfig, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    await state.clear()
    caption = menu_service.caption("faq", texts.FAQ, merchant_id)
    offer, agreement, privacy = config.offer_url, config.agreement_url, config.privacy_url
    support = config.support_contact
    if merchant_id != HEAD_MERCHANT_ID:
        # Франшиза по умолчанию наследует ссылки платформы (оферта и т.д.); если
        # франшиза задала своё — оно важнее. Своё значение документа может быть
        # ссылкой (https://…) или текстом — тогда кнопка открывает текст в боте.
        from ..services import msettings as msettings_service
        async with db.session() as session:
            vals = await msettings_service.all_for(session, merchant_id)
        offer = _doc_value(vals.get(msettings_service.URL_OFFER), "offer") or config.offer_url
        agreement = _doc_value(vals.get(msettings_service.URL_AGREEMENT), "agreement") or config.agreement_url
        privacy = _doc_value(vals.get(msettings_service.URL_PRIVACY), "privacy") or config.privacy_url
        support = vals.get(msettings_service.SUPPORT) or config.support_contact
    if not offer and support:
        caption += texts.FAQ_NO_OFFER.format(support=support)
    await render(
        call, banner="faq", caption=caption,
        reply_markup=kb.faq_kb(offer, agreement, privacy, merchant_id, support_url=support),
    )
    await call.answer()


def _is_url(v: str) -> bool:
    return bool(v) and v.strip().startswith(("http://", "https://", "tg://"))


def _doc_value(raw: Optional[str], which: str) -> Optional[str]:
    """Значение для кнопки документа: ссылка как есть, текст → cb:faqdoc:<which>."""
    if not raw:
        return None
    return raw if _is_url(raw) else f"cb:faqdoc:{which}"


_DOC_KEY = {"offer": "URL_OFFER", "agreement": "URL_AGREEMENT", "privacy": "URL_PRIVACY"}
_DOC_TITLE = {"offer": "Публичная оферта", "agreement": "Пользовательское соглашение",
              "privacy": "Политика конфиденциальности"}


@router.callback_query(F.data.startswith("faqdoc:"))
async def cb_faq_doc(
    call: CallbackQuery, db: Database, merchant_id: int = HEAD_MERCHANT_ID
) -> None:
    which = call.data.split(":", 1)[1]
    from ..services import msettings as msettings_service
    key = getattr(msettings_service, _DOC_KEY.get(which, ""), None)
    text = None
    if key:
        async with db.session() as session:
            text = await msettings_service.get(session, merchant_id, key)
    if not text:
        await call.answer("Документ недоступен", show_alert=True)
        return
    title = _DOC_TITLE.get(which, "Документ")
    body = f"<b>{title}</b>\n\n{text}"[:4096]  # лимит текста Telegram
    kb_b = InlineKeyboardBuilder()
    kb_b.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="faq"))
    # Показываем документ как текст (без баннера) — чтобы вместить длинный текст.
    msg = call.message
    try:
        await msg.edit_text(body, reply_markup=kb_b.as_markup())
    except Exception:  # noqa: BLE001 — было фото: пересоздаём сообщением
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        await msg.answer(body, reply_markup=kb_b.as_markup())
    await call.answer()


@router.callback_query(F.data == "catalog")
async def cb_catalog(
    call: CallbackQuery, db: Database, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    await state.clear()
    async with db.session() as session:
        products = await catalog_service.list_products(
            session, exclude_head_only=merchant_id != HEAD_MERCHANT_ID
        )
        ov = await mcatalog_service.overrides_map(
            session, merchant_id, mcatalog_service.PRODUCT, [p.id for p in products]
        )
    caption = menu_service.caption("catalog", texts.CHOOSE_PRODUCT, merchant_id) if products else texts.CATALOG_EMPTY
    # Верхний уровень — сеткой по 2 в ряд (категории-плитки).
    await render(
        call, banner="catalog", caption=caption,
        reply_markup=kb.products_kb(products, columns=2, overrides=ov),
    )
    await call.answer()


@router.callback_query(F.data.startswith("prod:"))
async def cb_product(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    state: FSMContext, merchant_id: int = HEAD_MERCHANT_ID, soc: SocProofClient = None,
    panels: dict = None, nsgifts=None,
) -> None:
    product_id = int(call.data.split(":", 1)[1])
    await state.clear()
    is_franchise = merchant_id != HEAD_MERCHANT_ID
    async with db.session() as session:
        product = await catalog_service.get_product(session, product_id)
        if not product or (is_franchise and product.head_only):
            await call.answer("Товар недоступен", show_alert=True)
            return
        # Спец-кнопка «Пополнить Steam» — свой флоу (логин → валюта → сумма).
        if product.game == "STEAM_TOPUP":
            await _start_steam(call, db, state, fzr, merchant_id)
            return
        # Спец-кнопка «Телеграм Звёзды» — свой флоу (@username → количество).
        if product.game == "TG_STARS":
            await _start_stars(call, db, state, fzr, merchant_id)
            return
        parent_id = product.parent_id
        children = await catalog_service.list_children(
            session, product_id, exclude_head_only=is_franchise
        )
        # «Звёзды»-категория: если внутри только товар-звёзды (TG_STARS) — открыть
        # пакеты сразу, без лишнего уровня «Своё количество».
        if children and all((c.game or "") == "TG_STARS" for c in children):
            await _start_stars(call, db, state, fzr, merchant_id)
            return
        # Переопределения франшизы для этого товара и его дочерних элементов.
        p_ov = await mcatalog_service.get_override(
            session, merchant_id, mcatalog_service.PRODUCT, product_id
        )
        p_title = mcatalog_service.disp_title(product, p_ov)
        p_desc = mcatalog_service.disp_description(product, p_ov)
        # Курс в описании ({курс:1.38}) показываем с наценкой этого магазина,
        # чтобы у франшизы отображаемый курс совпадал с её реальной ценой.
        _dm = await mprice_service.default_markup(session, merchant_id)
        p_desc = ratetext_service.apply_markup(p_desc, _dm)
        p_emoji_id = mcatalog_service.disp_emoji(product, p_ov)
        prod_emoji = texts.ce(p_emoji_id or "5298953332079999355", "🎮")

        # Куда вести кнопку «Назад»: к родительской категории или в каталог.
        back = f"prod:{parent_id}" if parent_id else "catalog"

        # Баннер категории принадлежит владельцу (его file_id привязан к его боту).
        # У франшиз баннеры владельца не показываем — экран без картинки (только текст),
        # как и остальные баннеры франшизы.
        banner_photo = None if is_franchise else (product.banner_file_id or None)

        if children:
            ch_ov = await mcatalog_service.overrides_map(
                session, merchant_id, mcatalog_service.PRODUCT, [c.id for c in children]
            )
            caption = f"{prod_emoji} <b>{p_title}</b>"
            if p_desc:
                caption += f"\n\n{p_desc}"
            caption += "\n\nВыберите категорию:"
            markup = kb.products_kb(children, back=back, back_text="Назад", columns=2, overrides=ch_ov)
            await render(
                call, banner="catalog", caption=caption,
                reply_markup=markup, photo=banner_photo,
            )
            await call.answer()
            return

        from ..services import gamepass
        custom = not is_franchise and product.is_active and await gamepass.limits(session, product_id)
        variants = await catalog_service.list_variants(session, product_id)
        owner_prices = {v.id: _owner_price(v, config) for v in variants}
        client_prices = await mprice_service.client_prices(session, merchant_id, owner_prices)
        _smm_ids = {v.id for v in variants if smm_panels.is_smm(v.source)}
        prices = {}
        for vid, p in client_prices.items():
            if p <= 0:
                prices[vid] = "—"
            elif vid in _smm_ids:
                prices[vid] = f"{texts.rub(p)}/1000"
            else:
                prices[vid] = texts.rub(p)
        stock = await stock_service.counts_by_variant(session, [v.id for v in variants])
        v_ov = await mcatalog_service.overrides_map(
            session, merchant_id, mcatalog_service.VARIANT, [v.id for v in variants]
        )

    if not variants and not custom:
        await call.answer("Нет доступных номиналов", show_alert=True)
        return

    # Живой сток поставщиков «под заказ» (FazerCard + NS.Gifts).
    stock = dict(stock)
    stock.update(await catalog_service.live_stock(fzr, nsgifts, variants))
    # SMM soc-proof: 1 — услуга есть у поставщика (под заказ), 0 — пропала.
    for vid, ok in (await catalog_service.smm_available(panels or {"socproof": soc}, variants)).items():
        stock[vid] = 1 if ok else 0

    caption = f"{prod_emoji} <b>{p_title}</b>"
    if p_desc:
        caption += f"\n\n{p_desc}"
    caption += "\n\nВыберите номинал:"
    await render(
        call,
        banner="catalog",
        caption=caption,
        reply_markup=kb.variants_kb(
            variants, prices, stock, config.currency,
            product_icon=p_emoji_id, back=back, overrides=v_ov,
            gamepass_pid=product_id if custom else None,
        ),
        photo=banner_photo,
    )
    await call.answer()


async def _instant_old_price(session, variant, merchant_id, config, price):
    """Для скидочного (Instant use) номинала — цена обычного товара (для
    зачёркивания), если обычный дороже. Иначе None."""
    if not (variant.fzr_a and variant.fzr_a.endswith("_instant_use")):
        return None
    from sqlalchemy import select as _sel
    from ..db.models import InstantCandidate, Variant as _V
    cand = await session.scalar(
        _sel(InstantCandidate).where(
            InstantCandidate.fzr_a == variant.fzr_a,
            InstantCandidate.fzr_b == variant.fzr_b,
        )
    )
    if not (cand and cand.regular_variant_id):
        return None
    reg = await session.get(_V, cand.regular_variant_id)
    if reg is None:
        return None
    rp = await _client_price(session, merchant_id, reg, config)
    return rp if (rp and rp > price) else None


@router.callback_query(F.data.startswith("var:"))
async def cb_variant(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    state: FSMContext, merchant_id: int = HEAD_MERCHANT_ID, soc: SocProofClient = None,
    panels: dict = None, nsgifts=None,
) -> None:
    await state.clear()  # сбросить незавершённый сбор данных топапа (в т.ч. отмену)
    variant_id = int(call.data.split(":", 1)[1])
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, variant_id, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active:
            await call.answer("Недоступно", show_alert=True)
            return
        is_steam = variant.source == "fazercard" and variant.fzr_kind == "steam"
        is_stars = variant.source == "fazercard" and variant.fzr_kind == "stars"
    if is_steam:
        # Steam-пополнение — свой флоу (логин → валюта → сумма).
        await _start_steam(call, db, state, fzr, merchant_id)
        return
    if is_stars:
        await _start_stars(call, db, state, fzr, merchant_id)
        return
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, variant_id, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        client_price = await _client_price(session, merchant_id, variant, config)
        v_ov = await mcatalog_service.get_override(
            session, merchant_id, mcatalog_service.VARIANT, variant_id
        )
        v_title = mcatalog_service.disp_title(variant, v_ov)
        in_stock = await stock_service.available_count(session, variant_id)
        ondemand = variant.source in ("fazercard", "nsgifts")
        is_vpn = variant.source == "vpnresellers"
        is_smm = smm_panels.is_smm(variant.source)
        smm_min = int(variant.smm_min or 1)
        smm_max = int(variant.smm_max or 0)
        back = f"prod:{variant.product_id}"
        old_price = await _instant_old_price(session, variant, merchant_id, config, client_price)
        if ondemand:
            fz = await catalog_service.live_stock(fzr, nsgifts, [variant])
            in_stock = fz.get(variant.id)  # int (реальный сток) или None (неизвестно)

    out = False
    # SMM: просто название + цена за 1000, без «в наличии». «Нет в наличии» —
    # только если услуга пропала у поставщика.
    if is_smm:
        av = await catalog_service.smm_available(panels or {"socproof": soc}, [variant])
        if av.get(variant_id, True):
            price_str = f"{texts.rub(client_price)} за 1000" if client_price > 0 else "—"
            hi = smm_max or "—"
            caption = (
                f"<b>{v_title}</b>\n"
                f"Цена: <b>{price_str}</b>\n"
                f"Количество: от {smm_min} до {hi}"
            )
            if variant.description:
                caption += f"\n\n{variant.description}"
        else:
            out = True
            caption = f"<b>{v_title}</b>\nСтатус: ❌ нет в наличии"
        markup = kb.out_of_stock_kb(back) if out else kb.buy_kb(variant_id, back=back)
        await render(call, banner="catalog", caption=caption, reply_markup=markup)
        await call.answer()
        return

    if is_vpn:
        note = "в наличии ✅ (выдача сразу после оплаты)"
    elif ondemand:
        if in_stock is None:
            note = "в наличии ✅ (выдача за пару минут)"
        elif in_stock > 0:
            note = f"в наличии: {in_stock} шт ✅"
        else:
            note = "❌ нет в наличии"      # нет у поставщика
            out = True
    elif in_stock > 0:
        note = f"в наличии: {in_stock} шт ✅"
    else:
        note = texts.OUT_OF_STOCK_NOTE
        out = True
    if client_price > 0 and old_price:
        price_str = f"<s>{texts.rub(old_price)}</s> {texts.rub(client_price)}"
    else:
        price_str = texts.rub(client_price) if client_price > 0 else "—"
    caption = (
        f"<b>{v_title}</b>\n"
        f"Цена: <b>{price_str}</b>\n"
        f"Статус: {note}"
    )
    # Нет в наличии — не даём купить (иначе покупка упала бы в ошибку и возврат).
    markup = kb.out_of_stock_kb(back) if out else kb.buy_kb(variant_id, back=back)
    await render(call, banner="catalog", caption=caption, reply_markup=markup)
    await call.answer()


async def _render_quantity(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    variant_id: int, qty: int, merchant_id: int = HEAD_MERCHANT_ID, nsgifts=None,
) -> None:
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, variant_id, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active:
            await call.answer("Недоступно", show_alert=True)
            return
        price = await _client_price(session, merchant_id, variant, config)
        # Скидочный номинал (Instant use): зачёркнутая цена обычного товара.
        old_price = await _instant_old_price(session, variant, merchant_id, config, price)
        in_stock = await stock_service.available_count(session, variant_id)
        balance = await get_balance(session, call.from_user.id, merchant_id)
        ondemand = variant.source in ("fazercard", "nsgifts")
        is_vpn = variant.source == "vpnresellers"
        live = None
        if ondemand:
            fz = await catalog_service.live_stock(fzr, nsgifts, [variant])
            live = fz.get(variant.id)  # int или None (неизвестно)

    if is_vpn:
        avail = 1  # VPN: один аккаунт за покупку (кол-во не выбирается)
    elif ondemand:
        # Неизвестный сток трактуем как доступный (ограничим общим капом).
        avail = MAX_QTY_CAP if live is None else live
    else:
        avail = in_stock

    if avail <= 0:
        await render(
            call, banner="catalog", caption=texts.OUT_OF_STOCK_FULL,
            reply_markup=kb.buy_kb(variant_id),
        )
        await call.answer()
        return

    max_qty = min(avail, MAX_QTY_CAP)
    qty = max(1, min(qty, max_qty))
    total = price * qty
    if ondemand:
        stock_label = "—" if live is None else live
    else:
        stock_label = in_stock

    await render(
        call,
        banner="catalog",
        caption=texts.CHOOSE_QUANTITY.format(
            item=variant.title,
            price=(f"<s>{texts.rub(old_price)}</s> {texts.rub(price)}"
                   if old_price else texts.rub(price)),
            stock=stock_label,
            balance=texts.rub(balance),
        ),
        reply_markup=kb.quantity_kb(variant_id, qty, total, config.currency, max_qty,
                                     lock_price=variant.price_mode == "robux"),
    )
    await call.answer()


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    state: FSMContext, merchant_id: int = HEAD_MERCHANT_ID, soc: SocProofClient = None,
    panels: dict = None, nsgifts=None,
) -> None:
    variant_id = int(call.data.split(":", 1)[1])
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, variant_id, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        needs_fields = bool(variant and variant.is_active and _needs_fields(variant))
        is_steam = bool(variant and variant.source == "fazercard" and variant.fzr_kind == "steam")
        is_stars = bool(variant and variant.source == "fazercard" and variant.fzr_kind == "stars")
        is_smm = bool(variant and variant.is_active and smm_panels.is_smm(variant.source))
    if is_steam:
        await _start_steam(call, db, state, fzr, merchant_id)
        return
    if is_stars:
        await _start_stars(call, db, state, fzr, merchant_id)
        return
    if is_smm:
        await _start_smm(call, db, config, state, variant_id, merchant_id)
        return
    if needs_fields:
        await _start_topup(call, db, config, fzr, state, variant, merchant_id)
        return
    await _render_quantity(call, db, config, fzr, variant_id, 1, merchant_id, nsgifts=nsgifts)


@router.callback_query(F.data.startswith("qty:"))
async def cb_qty(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    merchant_id: int = HEAD_MERCHANT_ID, nsgifts=None,
) -> None:
    _, vid, n = call.data.split(":", 2)
    await _render_quantity(call, db, config, fzr, int(vid), int(n), merchant_id, nsgifts=nsgifts)


def _needs_fields(variant) -> bool:
    """Нужен ли сбор данных перед покупкой (топап или Telegram Stars/Premium)."""
    return (
        variant.source == "fazercard"
        and (variant.fzr_kind == "topup"
             or variant.fzr_a in ("telegram_stars", "telegram_premium"))
    )


# ── Покупка топапа: сбор данных игрока (fields) ──────────────────────────────
async def _start_topup(
    call, db, config, fzr, state, variant, merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    async with db.session() as session:
        price = await _client_price(session, merchant_id, variant, config)
    note = None
    if variant.fzr_a in ("telegram_stars", "telegram_premium"):
        # Telegram Stars/Premium: нужен только @username получателя.
        fields = [{"key": "telegram_username", "label": "Получатель (@username)", "type": "text"}]
        note = "Введите Telegram @username получателя — зачисление придёт на него."
    else:
        try:
            meta = await asyncio.to_thread(fzr.topup_meta, variant.fzr_a)
        except Exception:  # noqa: BLE001
            await call.answer("Поставщик недоступен, попробуйте позже", show_alert=True)
            return
        fields = meta.get("fields") or []
        note = meta.get("note")
    await state.set_state(BuyFlow.collecting)
    await state.update_data(
        vid=variant.id, fields=fields, idx=0, answers={},
        price_str=texts.rub(price), title=variant.title,
    )
    intro = f"🧩 <b>{variant.title}</b>\nЦена: <b>{texts.rub(price)}</b>"
    if note:
        intro += f"\n\nℹ️ {note}"
    await call.message.answer(intro)
    await _ask_next(call.message, state)
    await call.answer()


def _field_cancel_kb(vid: int) -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"var:{vid}"))
    return b


async def _ask_next(target: Message, state: FSMContext) -> None:
    data = await state.get_data()
    fields, idx = data["fields"], data["idx"]
    if idx >= len(fields):
        await _show_topup_confirm(target, state)
        return
    f = fields[idx]
    label = f.get("label") or f.get("key")
    ftype = (f.get("type") or "text").lower()
    opts = f.get("options") or []
    await state.set_state(BuyFlow.collecting)
    if ftype == "select" and opts:
        b = InlineKeyboardBuilder()
        for i, o in enumerate(opts):
            b.row(InlineKeyboardButton(text=str(o), callback_data=f"fsel:{i}"))
        b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"var:{data['vid']}"))
        await target.answer(f"Выберите «{label}»:", reply_markup=b.as_markup())
    else:
        await target.answer(
            f"Введите «{label}»:", reply_markup=_field_cancel_kb(data["vid"]).as_markup()
        )


async def _show_topup_confirm(target: Message, state: FSMContext) -> None:
    data = await state.get_data()
    lines = [f"🧾 <b>{data['title']}</b>", f"Цена: <b>{data['price_str']}</b>", "", "Данные:"]
    for f in data["fields"]:
        val = data["answers"].get(f["key"], "")
        lines.append(f"• {f.get('label') or f.get('key')}: <code>{val}</code>")
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=f"✅ Купить за {data['price_str']}", callback_data="tbuy"))
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"var:{data['vid']}"))
    await state.set_state(BuyFlow.confirming)
    await target.answer("\n".join(lines), reply_markup=b.as_markup())


@router.message(BuyFlow.collecting)
async def msg_collect_field(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    fields, idx = data["fields"], data["idx"]
    if idx >= len(fields):
        await _show_topup_confirm(message, state)
        return
    f = fields[idx]
    if (f.get("type") or "text").lower() == "select" and (f.get("options") or []):
        await message.answer("Пожалуйста, выберите вариант кнопкой выше.")
        return
    val = (message.text or "").strip()
    if not val:
        await message.answer("Пустое значение. Введите ещё раз.")
        return
    answers = dict(data["answers"])
    answers[f["key"]] = val
    await state.update_data(answers=answers, idx=idx + 1)
    await _ask_next(message, state)


@router.callback_query(BuyFlow.collecting, F.data.startswith("fsel:"))
async def cb_select_field(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    fields, idx = data["fields"], data["idx"]
    if idx >= len(fields):
        await call.answer()
        return
    opts = fields[idx].get("options") or []
    i = int(call.data.split(":", 1)[1])
    if i >= len(opts):
        await call.answer("Список устарел", show_alert=True)
        return
    answers = dict(data["answers"])
    answers[fields[idx]["key"]] = str(opts[i])
    await state.update_data(answers=answers, idx=idx + 1)
    await call.answer()
    await _ask_next(call.message, state)


@router.callback_query(BuyFlow.confirming, F.data == "tbuy")
async def cb_topup_confirm(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    state: FSMContext, merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    data = await state.get_data()
    vid, answers = data["vid"], data["answers"]
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, vid, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active:
            await state.clear()
            await call.answer("Недоступно", show_alert=True)
            return
        owner_price = price_rub_value(variant, config.default_markup_percent)
        unit_price = await mprice_service.client_price(
            session, merchant_id, variant.id, owner_price
        )
        await order_service.ensure_user(
            session, call.from_user.id, call.from_user.username,
            call.from_user.full_name, merchant_id,
        )
        try:
            order, codes = await order_service.purchase_from_balance(
                session, user_id=call.from_user.id, variant=variant,
                unit_price=unit_price, quantity=1, merchant_id=merchant_id,
                owner_unit_price=owner_price, fzr=fzr, topup_fields=answers,
            )
        except InsufficientBalance:
            await session.rollback()
            await state.clear()
            await buynow_ui.offer(
                call, db, config, state,
                variant_id=vid, unit_price=unit_price, owner_price=owner_price,
                qty=1, merchant_id=merchant_id, user_id=call.from_user.id,
                fields=answers,
            )
            return
        except SupplierError:
            await session.rollback()
            await notify_service.notify_admins(
                call.message.bot, config.admin_ids,
                f"⚠️ Поставщик отклонил заказ (<b>{variant.title}</b>) — "
                "проверьте баланс у поставщика. Деньги покупателю не списаны.",
            )
            await call.answer(
                "😔 Поставщик временно недоступен, деньги не списаны.", show_alert=True
            )
            return
        # Сохраняем собранные данные (для раздела «Не выполненные» и ручной выдачи).
        collected = [
            {"label": f.get("label") or f.get("key"), "value": answers.get(f["key"], "")}
            for f in data.get("fields", [])
        ]
        order.fields_json = json.dumps(collected, ensure_ascii=False)
        status = order.status
        order_id = order.id
        pending_note = await catalog_service.resolve_text(
            session, variant, "pending_text", texts.PENDING_NOTE_DEFAULT
        )
        delivered_text = await catalog_service.resolve_text(
            session, variant, "delivered_text", texts.TOPUP_ACCOUNT_DELIVERED
        )
        # Детальный текст для Звёзд / Premium (получатель + кол-во/срок).
        delivered_detailed = order_service.delivery_message(order, variant)
        await session.commit()
        total = unit_price
        balance = await get_balance(session, call.from_user.id, merchant_id)
        item_name = variant.title

    if status == OrderStatus.NEEDS_ACTION:
        await notify_service.notify_admins(
            call.message.bot, config.admin_ids,
            f"❗️ Заказ #{order_id} (<b>{item_name}</b>) требует ручной выдачи.\n"
            "Откройте «Админ-панель → Текущие заказы → Не выполненные».",
        )

    await state.clear()
    bal_str = texts.rub(balance)
    total_str = texts.rub(total)
    done_kb = kb.order_done_kb(order_id, vid)
    if status == OrderStatus.COMPLETED and codes:
        codes_text = "\n".join(f"<code>{c}</code>" for c in codes)
        await call.message.answer(
            texts.PURCHASE_SUCCESS.format(
                item=item_name, qty=1, total=total_str, balance=bal_str, codes=codes_text
            ),
            reply_markup=done_kb,
        )
    elif status == OrderStatus.COMPLETED:
        msg = delivered_detailed or delivered_text
        if msg:
            await call.message.answer(msg, reply_markup=done_kb)
        else:
            await call.message.answer("✅ Заказ выполнен!", reply_markup=done_kb)
    else:  # FULFILLING
        note = f"\n\n{pending_note}" if pending_note else ""
        await call.message.answer(
            texts.PURCHASE_PENDING.format(
                item=item_name, qty=1, total=total_str, balance=bal_str, note=note
            ),
            reply_markup=kb.after_purchase_kb(),
        )
    await call.answer("Готово ✅")


# ── Пополнение Steam по логину (свободная сумма, 4 валюты) ────────────────────
def _steam_cancel_kb() -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    return b.as_markup()


def _steam_currency_kb() -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    row = [
        InlineKeyboardButton(text=steam_service.CURRENCY_LABELS[c], callback_data=f"scur:{c}")
        for c in steam_service.CURRENCIES
    ]
    b.row(*row[:2])
    b.row(*row[2:])
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    return b.as_markup()


def _fmt_amount(amount) -> str:
    d = Decimal(amount)
    if d == d.to_integral_value():
        return str(int(d))
    return f"{d.normalize()}"


async def _steam_variant(session):
    from sqlalchemy import select
    from ..db.models import Product, Variant
    pid = await session.scalar(select(Product.id).where(Product.game == "STEAM_TOPUP"))
    if not pid:
        return None
    return await session.scalar(
        select(Variant)
        .where(Variant.product_id == pid, Variant.is_active.is_(True))
        .order_by(Variant.sort_order)
    )


def _fmt_steam_rate(r) -> str:
    """Курс ₽ за 1 единицу: 2 знака при r>=1, иначе 4, без хвостовых нулей."""
    r = Decimal(r)
    s = f"{r:.2f}" if r >= Decimal(1) else f"{r:.4f}"
    s = s.rstrip("0").rstrip(".")
    return s or "0"


async def _steam_rates_block(session, fzr, variant_id: int, merchant_id: int) -> str:
    """Строки курса по каждой валюте (с учётом наценки магазина/франшизы)."""
    if fzr is None:
        return ""
    try:
        fzr_rates = await steam_service.get_fzr_rates(fzr)
        markup = await steam_service.get_markup(session)
    except Exception:  # noqa: BLE001
        return ""
    lines = []
    for cur in steam_service.CURRENCIES:
        owner_rate = steam_service.rate_per_unit(cur, fzr_rates, markup=markup)
        client_rate = await mprice_service.markup_rate(session, merchant_id, variant_id, owner_rate)
        label = steam_service.CURRENCY_LABELS.get(cur, cur)
        lines.append(f"{label} — ~{_fmt_steam_rate(client_rate)} ₽")
    if not lines:
        return ""
    return "💱 <b>Курс</b> (₽ за 1 единицу):\n" + "\n".join(lines)


async def _start_steam(call: CallbackQuery, db: Database, state: FSMContext,
                       fzr: FazerCardClient = None, merchant_id: int = HEAD_MERCHANT_ID) -> None:
    async with db.session() as session:
        variant = await _steam_variant(session)
        if not variant:
            await call.answer("Пополнение Steam сейчас недоступно", show_alert=True)
            return
        rates_block = await _steam_rates_block(session, fzr, variant.id, merchant_id)
    await state.set_state(SteamFlow.login)
    await state.update_data(svid=variant.id)
    text = texts.steam_ask_login(rates_block)
    await call.message.answer(text, reply_markup=_steam_cancel_kb())
    await call.answer()


@router.message(SteamFlow.login)
async def msg_steam_login(
    message: Message, fzr: FazerCardClient, state: FSMContext
) -> None:
    login = (message.text or "").strip()
    if not login:
        await message.answer("Введите логин Steam")
        return
    ok = True
    try:
        res = await asyncio.to_thread(fzr.steam_check_login, login)
        if isinstance(res, dict) and "valid" in res:
            ok = bool(res.get("valid"))
    except Exception:  # noqa: BLE001 — если проверка недоступна, не блокируем
        ok = True
    if not ok:
        await message.answer(texts.STEAM_LOGIN_INVALID)
        return
    await state.update_data(login=login)
    await state.set_state(SteamFlow.currency)
    await message.answer(
        texts.STEAM_ASK_CURRENCY.format(login=login), reply_markup=_steam_currency_kb()
    )


@router.callback_query(SteamFlow.currency, F.data.startswith("scur:"))
async def cb_steam_currency(
    call: CallbackQuery, db: Database, fzr: FazerCardClient, state: FSMContext
) -> None:
    cur = call.data.split(":", 1)[1].upper()
    if cur not in steam_service.CURRENCIES:
        await call.answer("Валюта недоступна", show_alert=True)
        return
    data = await state.get_data()
    async with db.session() as session:
        lo, hi = await steam_service.get_limits(session)
        markup = await steam_service.get_markup(session)
    fzr_rates = await steam_service.get_fzr_rates(fzr)
    rate = steam_service.rate_per_unit(cur, fzr_rates, markup=markup)
    rate_s = f"{rate:.2f}".rstrip("0").rstrip(".") if rate >= 1 else f"{rate:.4f}".rstrip("0").rstrip(".")
    await state.update_data(currency=cur)
    await state.set_state(SteamFlow.amount)
    await call.message.answer(
        f"💱 Курс: <b>~{rate_s} ₽</b> за 1 {cur}\n\n"
        + texts.STEAM_ASK_AMOUNT.format(
            login=data.get("login", ""), currency=cur,
            min=texts.rub(lo), max=texts.rub(hi),
        ),
        reply_markup=_steam_cancel_kb(),
    )
    await call.answer()


@router.message(SteamFlow.amount)
async def msg_steam_amount(
    message: Message, db: Database, fzr: FazerCardClient, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    raw = (message.text or "").strip().replace(",", ".").replace(" ", "")
    try:
        amount = Decimal(raw)
    except Exception:  # noqa: BLE001
        amount = None
    if amount is None or amount <= 0:
        await message.answer(texts.STEAM_AMOUNT_BAD)
        return
    data = await state.get_data()
    currency, login = data.get("currency", "RUB"), data.get("login", "")
    async with db.session() as session:
        fzr_rates = await steam_service.get_fzr_rates(fzr)
        markup = await steam_service.get_markup(session)
        lo, hi = await steam_service.get_limits(session)
        balance = await get_balance(session, message.from_user.id, merchant_id)
    owner_price = steam_service.price_rub(amount, currency, fzr_rates, markup=markup)
    c_usd = steam_service.cost_usd(amount, currency, fzr_rates)
    if owner_price < lo or owner_price > hi:
        await message.answer(
            texts.STEAM_AMOUNT_RANGE.format(
                min=texts.rub(lo), max=texts.rub(hi), price=texts.rub(owner_price)
            )
        )
        return
    # Цена клиента франшизы = цена владельца + %-наценка мерчанта (для головного — равна).
    async with db.session() as session:
        svid = data.get("svid")
        price = await mprice_service.markup_price(session, merchant_id, svid, owner_price)
    amt_str = _fmt_amount(amount)
    await state.update_data(
        amount=amt_str, price=str(price), owner_price=str(owner_price), cost_usd=str(c_usd)
    )
    await state.set_state(SteamFlow.confirming)
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=f"✅ Оплатить {texts.rub(price)}", callback_data="sbuy"))
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    await message.answer(
        texts.STEAM_CONFIRM.format(
            login=login, amount=amt_str, currency=currency,
            price=texts.rub(price), balance=texts.rub(balance),
        ),
        reply_markup=b.as_markup(),
    )


@router.callback_query(SteamFlow.confirming, F.data == "sbuy")
async def cb_steam_buy(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    state: FSMContext, merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    data = await state.get_data()
    vid = data.get("svid")
    login, currency = data.get("login", ""), data.get("currency", "RUB")
    amount = data.get("amount", "")
    price = Decimal(data.get("price", "0"))
    owner_price = Decimal(data.get("owner_price", data.get("price", "0")))
    cost_usd = data.get("cost_usd", "0")
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, vid, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active:
            await state.clear()
            await call.answer("Недоступно", show_alert=True)
            return
        await order_service.ensure_user(
            session, call.from_user.id, call.from_user.username,
            call.from_user.full_name, merchant_id,
        )
        try:
            order, _codes = await order_service.purchase_from_balance(
                session, user_id=call.from_user.id, variant=variant,
                unit_price=price, quantity=1, merchant_id=merchant_id,
                owner_unit_price=owner_price, fzr=fzr,
                topup_fields={
                    "steam_login": login, "amount": amount,
                    "currency": currency, "_cost_usd": cost_usd,
                },
            )
        except InsufficientBalance:
            await session.rollback()
            await state.clear()
            await buynow_ui.offer(
                call, db, config, state,
                variant_id=vid, unit_price=price, owner_price=owner_price,
                qty=1, merchant_id=merchant_id, user_id=call.from_user.id,
                fields={
                    "steam_login": login, "amount": amount,
                    "currency": currency, "_cost_usd": cost_usd,
                },
            )
            return
        except SupplierError:
            await session.rollback()
            await notify_service.notify_admins(
                call.message.bot, config.admin_ids,
                f"⚠️ Поставщик отклонил пополнение Steam (логин <b>{login}</b>). "
                "Деньги покупателю не списаны.",
            )
            await call.answer(
                "😔 Поставщик временно недоступен, деньги не списаны.", show_alert=True
            )
            return
        order.fields_json = json.dumps(
            [
                {"label": "Логин Steam", "value": login},
                {"label": "Сумма", "value": f"{amount} {currency}"},
            ],
            ensure_ascii=False,
        )
        status = order.status
        order_id = order.id
        pending_note = await catalog_service.resolve_text(
            session, variant, "pending_text", texts.PENDING_NOTE_DEFAULT
        )
        await session.commit()
        balance = await get_balance(session, call.from_user.id, merchant_id)

    await state.clear()
    if status == OrderStatus.NEEDS_ACTION:
        await notify_service.notify_admins(
            call.message.bot, config.admin_ids,
            f"❗️ Пополнение Steam #{order_id} (логин <b>{login}</b>) требует ручной обработки.\n"
            "Откройте «Админ-панель → Текущие заказы → Не выполненные».",
        )
    done_kb = kb.order_done_kb(order_id, vid)
    if status == OrderStatus.COMPLETED:
        await call.message.answer(
            texts.STEAM_DELIVERED.format(login=login, amount=amount, currency=currency),
            reply_markup=done_kb,
        )
    else:
        note = f"\n\n{pending_note}" if pending_note else ""
        await call.message.answer(
            texts.PURCHASE_PENDING.format(
                item="Пополнение Steam", qty=1, total=texts.rub(price),
                balance=texts.rub(balance), note=note,
            ),
            reply_markup=kb.after_purchase_kb(),
        )
    await call.answer("Готово ✅")


# ── Telegram Звёзды (свободный выбор количества, умная цена) ──────────────────
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def _stars_cancel_kb() -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    return b.as_markup()


async def _stars_variant(session):
    from sqlalchemy import select
    from ..db.models import Product, Variant
    pid = await session.scalar(select(Product.id).where(Product.game == "TG_STARS"))
    if not pid:
        return None
    return await session.scalar(
        select(Variant)
        .where(Variant.product_id == pid, Variant.is_active.is_(True))
        .order_by(Variant.sort_order)
    )


# Готовые пакеты звёзд (кнопки в 2 столбика). Показываются только те, что в лимитах.
_STAR_PACKAGES = [50, 75, 100, 150, 250, 350, 500, 750, 1000, 1500]


def _stars_btn(text: str, data: str, emoji_val, color):
    """Кнопка звёзд с настраиваемым эмодзи (премиум/символ) и цветом."""
    ev = (emoji_val or "").strip()
    icon = None
    if ev and ev != "none":
        if ev.isdigit():
            icon = ev                      # премиум-эмодзи
        else:
            text = f"{ev} {text}"          # обычный символ — в текст
    return kb._b(text, callback_data=data, style=(color or None), icon=icon)


async def _stars_price(session, fzr, qty: int, merchant_id: int, stvid):
    """(цена_клиента, цена_владельца, себестоимость_usd) для qty звёзд."""
    pps, _amin, _amax = await stars_service.get_quote(fzr)
    markup = await stars_service.get_markup(session)
    per_star = await stars_service.get_price_per_star(session)
    owner = stars_service.owner_price(qty, per_star=per_star, pps=pps, markup=markup)
    c_usd = stars_service.cost_usd(qty, pps)
    client = await mprice_service.markup_price(session, merchant_id, stvid, owner)
    return client, owner, c_usd


async def _start_stars(call: CallbackQuery, db: Database, state: FSMContext,
                       fzr: FazerCardClient = None, merchant_id: int = HEAD_MERCHANT_ID) -> None:
    async with db.session() as session:
        variant = await _stars_variant(session)
        if not variant:
            await call.answer("Telegram Звёзды сейчас недоступны", show_alert=True)
            return
        stvid = variant.id
        pps, api_min, api_max = await stars_service.get_quote(fzr)
        lo, hi = await stars_service.get_limits(session, api_min=api_min, api_max=api_max)
        markup = await stars_service.get_markup(session)
        per_star = await stars_service.get_price_per_star(session)
        cfg = await stars_service.button_config(session)
        pkgs = [q for q in _STAR_PACKAGES if lo <= q <= hi]
        prices = {}
        for q in pkgs:
            owner = stars_service.owner_price(q, per_star=per_star, pps=pps, markup=markup)
            prices[q] = await mprice_service.markup_price(session, merchant_id, stvid, owner)
        # Курс за 1 звезду с учётом наценки магазина (у франшизы — её наценка).
        owner_1000 = stars_service.owner_price(1000, per_star=per_star, pps=pps, markup=markup)
        client_1000 = await mprice_service.markup_price(session, merchant_id, stvid, owner_1000)
    pstar = Decimal(client_1000) / Decimal(1000)
    pstar_s = f"{pstar:.2f}".rstrip("0").rstrip(".")
    rate_line = f'{texts.ce("5890883384057533697", "⭐")} Курс — {pstar_s} ₽ за 1 звезду'

    await state.set_state(StarsFlow.menu)
    await state.update_data(stvid=stvid)
    b = InlineKeyboardBuilder()
    buf = []
    for q in pkgs:
        buf.append(_stars_btn(f"{q} · {texts.rub(prices[q])}", f"stpkg:{q}",
                              cfg["pkg_emoji"], cfg["pkg_color"]))
        if len(buf) == 2:
            b.row(*buf); buf = []
    if buf:
        b.row(*buf)
    b.row(kb._b("Своё количество", callback_data="stcust", style="primary",
                icon="6039614175917903752"))
    b.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="catalog"))
    await call.message.answer(texts.STARS_INTRO.format(rate_line=rate_line), reply_markup=b.as_markup())
    await call.answer()


async def _ask_stars_recipient(msg: Message, db: Database, state: FSMContext, qty: int) -> None:
    """Экран выбора получателя: «Себе» / «Другому» (оформление из настроек)."""
    await state.set_state(StarsFlow.menu)
    async with db.session() as session:
        cfg = await stars_service.button_config(session)
    b = InlineKeyboardBuilder()
    b.row(
        _stars_btn(cfg["self_text"], "stself", cfg["self_emoji"], cfg["self_color"]),
        _stars_btn(cfg["other_text"], "stoth", cfg["other_emoji"], cfg["other_color"]),
    )
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    await msg.answer(texts.STARS_ASK_RECIPIENT.format(qty=qty), reply_markup=b.as_markup())


@router.callback_query(StarsFlow.menu, F.data.startswith("stpkg:"))
async def cb_stars_pkg(
    call: CallbackQuery, db: Database, fzr: FazerCardClient, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    qty = int(call.data.split(":", 1)[1])
    async with db.session() as session:
        _pps, amin, amax = await stars_service.get_quote(fzr)
        lo, hi = await stars_service.get_limits(session, api_min=amin, api_max=amax)
    if not (lo <= qty <= hi):
        await call.answer("Этот пакет сейчас недоступен", show_alert=True)
        return
    await state.update_data(qty=qty)
    await _ask_stars_recipient(call.message, db, state, qty)
    await call.answer()


@router.callback_query(StarsFlow.menu, F.data == "stcust")
async def cb_stars_custom(
    call: CallbackQuery, db: Database, fzr: FazerCardClient, state: FSMContext
) -> None:
    async with db.session() as session:
        _pps, amin, amax = await stars_service.get_quote(fzr)
        lo, hi = await stars_service.get_limits(session, api_min=amin, api_max=amax)
    await state.set_state(StarsFlow.quantity)
    await call.message.answer(
        texts.STARS_ASK_QTY_SIMPLE.format(min=lo, max=hi), reply_markup=_stars_cancel_kb()
    )
    await call.answer()


@router.message(StarsFlow.quantity)
async def msg_stars_quantity(
    message: Message, db: Database, fzr: FazerCardClient, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    raw = (message.text or "").strip().replace(" ", "")
    try:
        qty = int(raw)
    except ValueError:
        qty = None
    if qty is None or qty <= 0:
        await message.answer(texts.STARS_QTY_BAD)
        return
    async with db.session() as session:
        _pps, amin, amax = await stars_service.get_quote(fzr)
        lo, hi = await stars_service.get_limits(session, api_min=amin, api_max=amax)
    if qty < lo or qty > hi:
        await message.answer(texts.STARS_QTY_RANGE.format(min=lo, max=hi))
        return
    await state.update_data(qty=qty)
    await _ask_stars_recipient(message, db, state, qty)


@router.callback_query(StarsFlow.menu, F.data == "stself")
async def cb_stars_self(
    call: CallbackQuery, db: Database, fzr: FazerCardClient, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    uname = (call.from_user.username or "").strip()
    if not uname:
        # нет @username — просим ввести вручную
        await state.set_state(StarsFlow.username)
        await call.message.answer(texts.STARS_SELF_NO_USERNAME, reply_markup=_stars_cancel_kb())
        await call.answer()
        return
    await state.update_data(username=uname)
    await _show_stars_confirm(call.message, db, state, call.from_user.id, merchant_id, fzr)
    await call.answer()


@router.callback_query(StarsFlow.menu, F.data == "stoth")
async def cb_stars_other(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(StarsFlow.username)
    await call.message.answer(texts.STARS_ASK_USERNAME_OTHER, reply_markup=_stars_cancel_kb())
    await call.answer()


@router.message(StarsFlow.username)
async def msg_stars_username(
    message: Message, db: Database, fzr: FazerCardClient, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    uname = (message.text or "").strip().lstrip("@")
    if not _USERNAME_RE.match(uname):
        await message.answer(texts.STARS_USERNAME_BAD)
        return
    await state.update_data(username=uname)
    await _show_stars_confirm(message, db, state, message.from_user.id, merchant_id, fzr)


async def _show_stars_confirm(msg: Message, db: Database, state: FSMContext,
                              user_id: int, merchant_id: int, fzr) -> None:
    data = await state.get_data()
    qty = int(data.get("qty", 0))
    uname = data.get("username", "")
    stvid = data.get("stvid")
    if not qty or not uname:
        await state.clear()
        await msg.answer("Сессия устарела, начните заново.")
        return
    async with db.session() as session:
        client, owner, c_usd = await _stars_price(session, fzr, qty, merchant_id, stvid)
        balance = await get_balance(session, user_id, merchant_id)
    await state.update_data(price=str(client), owner_price=str(owner), cost_usd=str(c_usd))
    await state.set_state(StarsFlow.confirming)
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=f"✅ Купить за {texts.rub(client)}", callback_data="stbuy"))
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    await msg.answer(
        texts.STARS_CONFIRM.format(
            username="@" + uname, qty=qty,
            price=texts.rub(client), balance=texts.rub(balance),
        ),
        reply_markup=b.as_markup(),
    )


@router.callback_query(StarsFlow.confirming, F.data == "stbuy")
async def cb_stars_buy(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    state: FSMContext, merchant_id: int = HEAD_MERCHANT_ID, fragment=None,
) -> None:
    data = await state.get_data()
    vid = data.get("stvid")
    uname = data.get("username", "")
    qty = int(data.get("qty", 0))
    price = Decimal(data.get("price", "0"))
    owner_price = Decimal(data.get("owner_price", data.get("price", "0")))
    cost_usd = data.get("cost_usd", "0")
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, vid, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active:
            await state.clear()
            await call.answer("Недоступно", show_alert=True)
            return
        await order_service.ensure_user(
            session, call.from_user.id, call.from_user.username,
            call.from_user.full_name, merchant_id,
        )
        try:
            order, _codes = await order_service.purchase_from_balance(
                session, user_id=call.from_user.id, variant=variant,
                unit_price=price, quantity=1, merchant_id=merchant_id,
                owner_unit_price=owner_price, fzr=fzr, fragment=fragment,
                topup_fields={
                    "telegram_username": uname, "stars_qty": qty,
                    "_cost_usd": cost_usd,
                },
            )
        except InsufficientBalance:
            await session.rollback()
            await state.clear()
            await buynow_ui.offer(
                call, db, config, state,
                variant_id=vid, unit_price=price, owner_price=owner_price,
                qty=1, merchant_id=merchant_id, user_id=call.from_user.id,
                fields={
                    "telegram_username": uname, "stars_qty": qty,
                    "_cost_usd": cost_usd,
                },
            )
            return
        except SupplierError:
            await session.rollback()
            await notify_service.notify_admins(
                call.message.bot, config.admin_ids,
                f"⚠️ Поставщик отклонил заказ звёзд (@{uname}, {qty} ⭐️). "
                "Деньги покупателю не списаны.",
            )
            await call.answer(
                "😔 Поставщик временно недоступен, деньги не списаны.", show_alert=True
            )
            return
        # ВАЖНО: если заказ ушёл через Fragment — в fields_json уже лежит состояние
        # оплаты (seqno_at_send), по которому поллер подтверждает выдачу. НЕ затираем
        # его витринными полями, иначе заказ навсегда зависнет в «Ждёт ручной».
        # (Веб-checkout делает такую же проверку.) Получателя/количество для показа
        # в этом случае берём из dict-состояния.
        if order.supplier != "fragment":
            order.fields_json = json.dumps(
                [
                    {"label": "Получатель", "value": "@" + uname},
                    {"label": "Количество", "value": f"{qty} ⭐️"},
                ],
                ensure_ascii=False,
            )
        status = order.status
        order_id = order.id
        pending_note = await catalog_service.resolve_text(
            session, variant, "pending_text", texts.PENDING_NOTE_DEFAULT
        )
        await session.commit()
        balance = await get_balance(session, call.from_user.id, merchant_id)

    await state.clear()
    if status == OrderStatus.NEEDS_ACTION:
        await notify_service.notify_admins(
            call.message.bot, config.admin_ids,
            f"❗️ Заказ звёзд #{order_id} (@{uname}, {qty} ⭐️) требует ручной обработки.\n"
            "Откройте «Админ-панель → Текущие заказы → Не выполненные».",
        )
    done_kb = kb.order_done_kb(order_id, vid)
    if status == OrderStatus.COMPLETED:
        await call.message.answer(
            texts.STARS_DELIVERED.format(username="@" + uname, qty=qty),
            reply_markup=done_kb,
        )
    else:
        note = f"\n\n{pending_note}" if pending_note else ""
        await call.message.answer(
            texts.PURCHASE_PENDING.format(
                item="Telegram Звёзды", qty=1, total=texts.rub(price),
                balance=texts.rub(balance), note=note,
            ),
            reply_markup=kb.after_purchase_kb(),
        )
    await call.answer("Готово ✅")


# ── Покупка SMM-услуги (soc-proof): количество → ссылка → подтверждение ───────
def _smm_cancel_kb() -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    return b


async def _smm_prices(session, merchant_id: int, variant, config: BotConfig):
    """(цена_владельца_за_1000, цена_клиента_за_1000) в рублях."""
    markup = variant.markup_percent
    if markup is None:
        markup = config.default_markup_percent
    owner = smm_service.sell_per_1000_rub(variant.smm_rate, markup)
    client = await mprice_service.client_price(session, merchant_id, variant.id, owner)
    return owner, client


async def _start_smm(
    call: CallbackQuery, db: Database, config: BotConfig, state: FSMContext,
    variant_id: int, merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, variant_id, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active or not smm_panels.is_smm(variant.source):
            await call.answer("Недоступно", show_alert=True)
            return
        _owner, client_1000 = await _smm_prices(session, merchant_id, variant, config)
    lo, hi = int(variant.smm_min or 1), int(variant.smm_max or 0)
    await state.set_state(SmmFlow.quantity)
    await state.update_data(
        vid=variant.id, title=variant.title, per1000=str(client_1000),
        smin=lo, smax=hi,
    )
    hi_txt = f"{hi}" if hi else "—"
    await call.message.answer(
        f"🧩 <b>{variant.title}</b>\n"
        f"Цена: <b>{texts.rub(client_1000)}</b> за 1000\n"
        f"Лимиты: от <b>{lo}</b> до <b>{hi_txt}</b>\n\n"
        "Сколько нужно? Пришлите <b>количество</b> числом.",
        reply_markup=_smm_cancel_kb().as_markup(),
    )
    await call.answer()


@router.message(SmmFlow.quantity)
async def msg_smm_quantity(
    message: Message, db: Database, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    data = await state.get_data()
    raw = (message.text or "").strip().replace(" ", "")
    err = smm_service.validate_quantity(raw, data.get("smin"), data.get("smax"))
    if err:
        await message.answer(err)
        return
    qty = int(raw)
    total = smm_service.order_total_rub(data.get("per1000"), qty)
    await state.update_data(qty=qty, total=str(total))
    await state.set_state(SmmFlow.link)
    await message.answer(
        f"Количество: <b>{qty}</b> · к оплате: <b>{texts.rub(total)}</b>\n\n"
        "Теперь пришлите <b>ссылку</b> для накрутки (на профиль / пост / видео).",
        reply_markup=_smm_cancel_kb().as_markup(),
    )


@router.message(SmmFlow.link)
async def msg_smm_link(
    message: Message, db: Database, state: FSMContext,
    merchant_id: int = HEAD_MERCHANT_ID,
) -> None:
    link = (message.text or "").strip()
    if not link or " " in link or "." not in link:
        await message.answer("Пришлите корректную ссылку (например https://t.me/...).")
        return
    data = await state.get_data()
    async with db.session() as session:
        balance = await get_balance(session, message.from_user.id, merchant_id)
    total = Decimal(data.get("total", "0"))
    await state.update_data(link=link)
    await state.set_state(SmmFlow.confirming)
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=f"✅ Оплатить {texts.rub(total)}", callback_data="smmbuy"))
    b.row(InlineKeyboardButton(text="⬅️ Отмена", callback_data="catalog"))
    await message.answer(
        f"🧾 <b>{data.get('title')}</b>\n"
        f"Количество: <b>{data.get('qty')}</b>\n"
        f"Ссылка: {link}\n"
        f"К оплате: <b>{texts.rub(total)}</b>\n"
        f"Баланс: <b>{texts.rub(balance)}</b>",
        reply_markup=b.as_markup(),
    )


@router.callback_query(SmmFlow.confirming, F.data == "smmbuy")
async def cb_smm_buy(
    call: CallbackQuery, db: Database, config: BotConfig,
    state: FSMContext, merchant_id: int = HEAD_MERCHANT_ID, soc: SocProofClient = None,
    panels: dict = None,
) -> None:
    data = await state.get_data()
    vid = data.get("vid")
    qty = int(data.get("qty", 0))
    link = data.get("link", "")
    async with db.session() as session:
        variant = await catalog_service.get_variant(session, vid, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active or not smm_panels.is_smm(variant.source):
            await state.clear()
            await call.answer("Недоступно", show_alert=True)
            return
        owner_1000, client_1000 = await _smm_prices(session, merchant_id, variant, config)
        client_total = smm_service.order_total_rub(client_1000, qty)
        owner_total = smm_service.order_total_rub(owner_1000, qty)
        await order_service.ensure_user(
            session, call.from_user.id, call.from_user.username,
            call.from_user.full_name, merchant_id,
        )
        try:
            order, _codes = await order_service.purchase_from_balance(
                session, user_id=call.from_user.id, variant=variant,
                unit_price=client_total, quantity=1, merchant_id=merchant_id,
                owner_unit_price=owner_total, soc=soc, panels=panels,
                smm_link=link, smm_quantity=qty,
            )
        except InsufficientBalance:
            await session.rollback()
            await state.clear()
            await buynow_ui.offer(
                call, db, config, state,
                variant_id=vid, unit_price=client_total, owner_price=owner_total,
                qty=1, merchant_id=merchant_id, user_id=call.from_user.id,
                smm_link=link, smm_quantity=qty,
            )
            return
        except SupplierError:
            await session.rollback()
            await notify_service.notify_admins(
                call.message.bot, config.admin_ids,
                f"⚠️ SMM-поставщик отклонил заказ (<b>{variant.title}</b>, {qty} шт). "
                "Деньги покупателю не списаны.",
            )
            await call.answer(
                "😔 Поставщик временно недоступен, деньги не списаны.", show_alert=True
            )
            return
        status = order.status
        order_id = order.id
        pending_note = await catalog_service.resolve_text(
            session, variant, "pending_text", texts.PENDING_NOTE_DEFAULT
        )
        await session.commit()
        balance = await get_balance(session, call.from_user.id, merchant_id)
        item_name = variant.title

    await state.clear()
    if status == OrderStatus.NEEDS_ACTION:
        await notify_service.notify_admins(
            call.message.bot, config.admin_ids,
            f"❗️ SMM-заказ #{order_id} (<b>{item_name}</b>, {qty} шт) требует ручной обработки.\n"
            "Откройте «Админ-панель → Текущие заказы → Не выполненные».",
        )
    note = f"\n\n{pending_note}" if pending_note else ""
    await call.message.answer(
        f"✅ Заказ #{order_id} принят!\n"
        f"<b>{item_name}</b> · {qty} шт\n"
        f"Списано: <b>{texts.rub(client_total)}</b> · баланс: <b>{texts.rub(balance)}</b>\n"
        f"Статус и прогресс — в разделе «🧾 Мои заказы»." + note,
        reply_markup=kb.after_purchase_kb(),
    )
    await call.answer("Готово ✅")


@router.callback_query(F.data.startswith("confirm:"))
async def cb_confirm(
    call: CallbackQuery, db: Database, config: BotConfig, fzr: FazerCardClient,
    state: FSMContext, vpn=None, merchant_id: int = HEAD_MERCHANT_ID, nsgifts=None,
) -> None:
    _, vid, n, *quote = call.data.split(":")
    variant_id, qty = int(vid), int(n)

    async with db.session() as session:
        variant = await catalog_service.get_variant(session, variant_id, exclude_head_only=merchant_id != HEAD_MERCHANT_ID)
        if not variant or not variant.is_active:
            await call.answer("Недоступно", show_alert=True)
            return
        is_vpn = variant.source == "vpnresellers"
        if is_vpn:
            qty = 1
        owner_price = price_rub_value(variant, config.default_markup_percent)
        unit_price = await mprice_service.client_price(
            session, merchant_id, variant.id, owner_price
        )
        if (variant.price_mode == "robux" or quote) and quote != [str(int(unit_price * qty * 100))]:
            await call.answer("Цена изменилась. Откройте номинал заново.", show_alert=True)
            return
        await order_service.ensure_user(
            session,
            user_id=call.from_user.id,
            username=call.from_user.username,
            full_name=call.from_user.full_name,
            merchant_id=merchant_id,
        )
        try:
            order, codes = await order_service.purchase_from_balance(
                session,
                user_id=call.from_user.id,
                variant=variant,
                unit_price=unit_price,
                quantity=qty,
                merchant_id=merchant_id,
                owner_unit_price=owner_price,
                fzr=fzr,
                vpn=vpn,
                nsgifts=nsgifts,
                public_base_url=config.public_base_url,
            )
        except InsufficientBalance:
            await session.rollback()
            await buynow_ui.offer(
                call, db, config, state,
                variant_id=variant_id, unit_price=unit_price, owner_price=owner_price,
                qty=qty, merchant_id=merchant_id, user_id=call.from_user.id,
            )
            return
        except OutOfStock:
            await session.rollback()
            in_stock = await stock_service.available_count(session, variant_id)
            await call.answer(
                texts.NOT_ENOUGH_STOCK.format(stock=in_stock), show_alert=True
            )
            return
        except SupplierError:
            await session.rollback()
            await notify_service.notify_admins(
                call.message.bot, config.admin_ids,
                f"⚠️ Поставщик отклонил заказ (<b>{variant.title}</b>) — "
                "проверьте баланс у поставщика. Деньги покупателю не списаны.",
            )
            await call.answer(
                "😔 Поставщик временно недоступен, деньги не списаны. "
                "Попробуйте позже.",
                show_alert=True,
            )
            return

        pending = order.status in (
            OrderStatus.FULFILLING, OrderStatus.NEEDS_ACTION
        ) and not codes
        needs_action = order.status == OrderStatus.NEEDS_ACTION
        order_id = order.id
        pending_note = await catalog_service.resolve_text(
            session, variant, "pending_text", texts.PENDING_NOTE_DEFAULT
        )
        await session.commit()
        total = unit_price * qty
        balance = await get_balance(session, call.from_user.id, merchant_id)
        item_name = variant.title

    if needs_action:
        await notify_service.notify_admins(
            call.message.bot, config.admin_ids,
            f"❗️ Заказ #{order_id} (<b>{item_name}</b>) требует ручной выдачи.\n"
            "Откройте «Админ-панель → Текущие заказы → Не выполненные».",
        )

    if pending:
        note = f"\n\n{pending_note}" if pending_note else ""
        await render(
            call,
            banner="catalog",
            caption=texts.PURCHASE_PENDING.format(
                item=item_name,
                qty=qty,
                total=texts.rub(total),
                balance=texts.rub(balance),
                note=note,
            ),
            reply_markup=kb.after_purchase_kb(),
        )
        await call.answer("Оформляем ⏳")
        return

    if is_vpn:
        # VPN: выдаём ссылку-подписку (кликабельна) + инструкцию по подключению.
        link = codes[0] if codes else (order.delivery_code or "")
        await call.message.answer(
            texts.VPN_DELIVERED.format(link=link),
            reply_markup=kb.order_done_kb(order_id, variant_id),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        await call.answer("Готово ✅")
        return

    codes_text = "\n".join(f"<code>{c}</code>" for c in codes)
    await render(
        call,
        banner="catalog",
        caption=texts.PURCHASE_SUCCESS.format(
            item=item_name,
            qty=qty,
            total=texts.rub(total),
            balance=texts.rub(balance),
            codes=codes_text,
        ),
        reply_markup=kb.order_done_kb(order_id, variant_id),
    )
    await call.answer("Готово ✅")
