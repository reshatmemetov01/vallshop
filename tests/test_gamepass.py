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
