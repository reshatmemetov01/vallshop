from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import roblox
from bot.db import Database, Product, Variant
from bot.db.models import User, Order, OrderStatus, TopUp, TopUpStatus, ActivationRequest
from bot.services import gamepass as gp, balance, buynow, catalog, orders
from bot.handlers import activation, gamepass as ui

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def db():
    db = Database("sqlite+aiosqlite:///:memory:")
    await db.create_all()
    async with db.session() as s:
        s.add_all([User(id=7), Product(id=1, title="Game Pass")])
        await s.flush()
        s.add(Variant(product_id=1, title="100 Robux", liog_product_id=0, liog_variation_id=-1))
        await balance.credit(s, 7, Decimal("4000"))
        await gp.configure(s, 1, (30, 5000))
        await s.commit()
    yield db
    await db.dispose()


async def test_limits_and_stock(db):
    async with db.session() as s:
        assert [v.title for v in await catalog.list_variants(s, 1)] == ["100 Robux"]
        v = await gp.variant_for(s, 1)
        for qty in (29, 5001):
            with pytest.raises(ValueError):
                await gp.purchase(s, 7, v, qty, "bad")
        for qty in (30, 5000):
            order = await gp.purchase(s, 7, v, qty, str(qty))
            assert not order.delivery_code
        assert await balance.get_balance(s, 7) == Decimal("227.50")
        await s.commit()
        with pytest.raises(IntegrityError):
            await gp.purchase(s, 7, v, 30, "30")
        await s.rollback()
        await gp.configure(s, 1, (50, 100))
        await s.commit()
        assert await gp.limits(s, 1) == (50, 100)
        with pytest.raises(ValueError):
            await gp.configure(s, 1, (100, 30))
        with pytest.raises(orders.InsufficientBalance):
            await balance.try_debit(s, 7, Decimal("220"))
            await gp.purchase(s, 7, await gp.variant_for(s, 1), 50, "low")
        await s.rollback()
        assert await balance.get_balance(s, 7) == Decimal("227.50")


async def test_checkout_and_retry(db, monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=7, user_id=7))
    cfg = SimpleNamespace(admin_ids=[1], is_admin=lambda uid: uid == 1)
    call = AsyncMock()
    call.from_user = SimpleNamespace(id=7, username="u", full_name="Test")
    call.data = "gpqty:1"
    await ui.ask(call, db, state)
    msg = call.message
    msg.from_user = call.from_user
    msg.text = "350"
    await ui.quote(msg, db, state)
    call.data = "gppay:" + (await state.get_data())["gp_ref"]
    await ui.pay(call, db, state, cfg)
    assert "500 R$" in call.bot.send_message.await_args.args[1]
    await ui.pay(call, db, state, cfg)
    async with db.session() as s:
        assert await balance.get_balance(s, 7) == Decimal("3737.50")
    call.data = "gpstart:1"
    call.from_user.id = 8
    await ui.start(call, db, state)
    assert await state.get_state() is None
    call.from_user.id = 7
    monkeypatch.setattr(roblox, "build_gamepass_report", lambda *a, **k: ("ok", 1, 500))
    admin = AsyncMock()
    admin.from_user.id = 1
    admin.message.text = "Review"
    for rid in (1, 2):
        await ui.start(call, db, state)
        msg.text = "Player"
        await activation.msg_nick(msg, db, cfg, state)
        msg.text = "12345"
        await activation.msg_place_id(msg, db, cfg, state)
        async with db.session() as s:
            req = await s.get(ActivationRequest, rid)
            assert not req.code and req.expected_price == 500
            assert not await gp.submit(s, 1, 7, 77)
        if rid == 1:
            admin.data = "ar:0:1"
            await activation.cb_admin_reason(admin, db, cfg)
            assert "код" not in admin.bot.send_message.await_args.args[1]
        else:
            admin.data = "aok:2"
            await activation.cb_admin_ok(admin, db, cfg)
    admin.data = "ar:0:1"
    await activation.cb_admin_reason(admin, db, cfg)
    async with db.session() as s:
        assert (await s.get(Order, 1)).status == OrderStatus.COMPLETED
        assert await balance.get_balance(s, 7) == Decimal("3737.50")


async def test_topup(db):
    async with db.session() as s:
        v = await gp.variant_for(s, 1)
        intent = buynow.make_intent(variant_id=v.id, qty=31, unit_price=gp.PRICE,
                                    fields={"gp_ref": "test"})
        await gp.set_rate(s, Decimal("0.90"))  # ранее выставленный счёт сохраняет цену
        s.add(TopUp(user_id=7, amount_usd=25, status=TopUpStatus.PAID,
                    client_ref="topup", buy_json=intent))
        await s.commit()
    bot = AsyncMock()
    for _ in range(2):
        await buynow.on_topup_paid_buy(db, bot, topup_id=1, bots=None, config=None, suppliers={})
    bot.send_message.assert_awaited_once()
    async with db.session() as s:
        assert (await s.scalar(select(Order))).quantity == 31
        assert await balance.get_balance(s, 7) == Decimal("3976.75")


async def test_fixed_pack_keeps_stock_code(db):
    from bot.db.models import StockItem
    from bot.keyboards import variants_kb
    async with db.session() as s:
        v, = await catalog.list_variants(s, 1)
        s.add(StockItem(variant_id=v.id, code="123-456-789"))
        await s.flush()
        markup = variants_kb([v], {v.id: "89 ₽"}, {v.id: 1}, gamepass_pid=1)
        assert markup.inline_keyboard[-2][0].callback_data == "gpqty:1"
        await gp.purchase(s, 7, await gp.variant_for(s, 1), 100, "custom")
        order, codes = await orders.purchase_from_balance(
            s, user_id=7, variant=v, unit_price=Decimal("89"), quantity=1)
        assert order.status == OrderStatus.COMPLETED
        assert codes == ["123-456-789"]
        assert await balance.get_balance(s, 7) == Decimal("3836")


async def test_admin_limits(db):
    from bot.handlers import admin_ui
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=7, user_id=7))
    cb = AsyncMock()
    cb.data = "agp:1"
    await admin_ui.gp_settings(cb, db, state)
    msg = AsyncMock()
    msg.text = "20 7000"
    await admin_ui.save_gp_settings(msg, db, state)
    async with db.session() as s:
        assert await gp.limits(s, 1) == (20, 7000)
        await gp.configure(s, 1, None)
        await s.commit()
        assert await gp.limits(s, 1) is None


async def test_rate_updates_packs_and_custom_only(db):
    from bot.services import pricing, mprice
    from bot.handlers import admin_ui

    async with db.session() as s:
        s.add(Product(id=2, title="Другое"))
        await s.flush()
        other = Variant(product_id=2, title="100 UC", price_rub=90, liog_product_id=0,
                        liog_variation_id=-1)
        pack = Variant(product_id=1, title="350 Robux", price_rub=100, liog_product_id=0,
                       liog_variation_id=-3)
        unclear = Variant(product_id=1, title="100 + 50", price_rub=120, liog_product_id=0,
                          liog_variation_id=-4)
        s.add_all([other, pack, unclear])
        await s.flush()
        custom = await gp.variant_for(s, 1)
        old = await gp.purchase(s, 7, custom, 350, "old")
        await s.commit()
        assert old.price_usd == Decimal("0.75")
        ids = other.id, pack.id, unclear.id, old.id

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=7, user_id=7))
    msg = AsyncMock()
    msg.text = "0,81"
    await admin_ui.save_robux_price(msg, db, state)
    assert "100 + 50" in msg.answer.await_args.args[0]
    async with db.session() as s:
        assert await gp.rate(s) == Decimal("0.81")
        pack = await s.get(Variant, ids[1])
        assert (await s.get(Variant, ids[0])).price_rub == 90
        assert (await s.get(Variant, ids[2])).price_rub == 120
        assert (await s.get(Order, ids[3])).price_usd == Decimal("0.75")
        assert (await s.scalar(select(Variant).where(Variant.title == "100 Robux"))).price_rub == 81
        price = pricing.price_rub_value(pack)
        assert price == Decimal("283.50")
        assert await mprice.client_price(s, 0, pack.id, price) == price
        assert (await mprice.client_prices(s, 0, {pack.id: price}))[pack.id] == price
        v = await gp.variant_for(s, 1)
        with pytest.raises(ValueError, match="изменилась"):
            await gp.purchase(s, 7, v, 350, "stale", quoted=Decimal("0.75"))
        fresh = await gp.purchase(s, 7, v, 350, "fresh")
        assert fresh.price_usd * fresh.quantity == price
        await gp.configure(s, 1, None)
        await gp.set_rate(s, Decimal("0.77"))
        assert pack.price_rub == Decimal("269.50")


async def test_robux_settings(db):
    from bot.handlers import admin_ui
    from bot import keyboards
    for invalid in ("0", "-1", "NaN", "1.555", "1e2", "0.", ""):
        with pytest.raises(ValueError):
            gp.parse_rate(invalid)
    assert gp.parse_rate("0.85") == gp.parse_rate("0,85")
    assert gp.pack_amount("💎 1 000 Robux") == 1000
    call = AsyncMock()
    await admin_ui.robux_home(call, db, AsyncMock())
    buttons = call.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert {"robux_price", "agp:1", "a_prod:1", "ac_home", "robux_photo"} <= {
        b.callback_data for row in buttons for b in row}
    kb = keyboards.quantity_kb(2, 1, Decimal("283.50"), "RUB", 2, lock_price=True)
    assert kb.inline_keyboard[1][0].callback_data == "confirm:2:1:28350"


async def test_stale_pack_confirmation_and_rounding(db):
    from bot.handlers import user
    from bot.services import mprice

    async with db.session() as s:
        v, = await catalog.list_variants(s, 1)
        await gp.set_rate(s, Decimal("0.85"))
        await s.commit()
        assert await mprice.client_price(s, 0, 999, Decimal("283.50")) == 284
    call = AsyncMock()
    call.from_user.id = 7
    call.data = f"confirm:{v.id}:1:7500"
    await user.cb_confirm(call, db, SimpleNamespace(default_markup_percent=0), None, AsyncMock())
    assert "Цена изменилась" in call.answer.await_args.args[0]
    async with db.session() as s:
        assert await balance.get_balance(s, 7) == 4000
