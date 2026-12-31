"""Активация кодов: расчёт цены Roblox и сервис кодов/заявок."""

import pytest

import roblox
from bot.db import Database
from bot.services import activation as act


def test_expected_price_table():
    assert roblox.parse_robux_amount("100Robux") == 100
    assert roblox.expected_gamepass_price(100) == 143
    assert roblox.expected_gamepass_price(400) == 572
    assert roblox.expected_gamepass_price(700) == 1000
    assert roblox.expected_gamepass_price(1000) == 1429
    assert roblox.expected_gamepass_price(None) is None


@pytest.fixture
async def db():
    database = Database("sqlite+aiosqlite:///:memory:")
    await database.create_all()
    yield database
    await database.dispose()


@pytest.mark.asyncio
async def test_add_find_and_lifecycle(db):
    async with db.session() as s:
        ok = await act.add_code(
            s, code="123-456-789", product="100Robux",
            instruction="инструкция", robux_amount=100,
        )
        assert ok
        # дубль не добавляется
        assert await act.add_code(s, code="123-456-789", product="x", instruction=None, robux_amount=None) is False
        await s.commit()

    async with db.session() as s:
        c = await act.find_code(s, "123-456-789")
        assert c and c.status == "free" and c.robux_amount == 100
        await act.mark_used(s, "123-456-789", 777)
        await s.commit()

    async with db.session() as s:
        c = await act.find_code(s, "123-456-789")
        assert c.status == "used" and c.used_by == 777
        counts = await act.code_counts(s)
        assert counts == {"total": 1, "free": 0, "used": 1}
        # возврат в свободные
        await act.set_free(s, "123-456-789")
        await s.commit()
        c = await act.find_code(s, "123-456-789")
        assert c.status == "free" and c.used_by is None


@pytest.mark.asyncio
async def test_request_decision(db):
    async with db.session() as s:
        req = await act.create_request(
            s, code="123-456-789", product="100Robux", user_id=5,
            username="@u", nickname="nick", expected_price=143, actual_price=100,
        )
        await s.commit()
        rid = req.id
        assert req.status == "review"

    async with db.session() as s:
        r = await act.decide_request(s, rid, "approved")
        await s.commit()
        assert r.status == "approved" and r.decided_at is not None


@pytest.mark.asyncio
async def test_place_photo_and_submission(db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    from bot.handlers import activation as flow
    from bot.db.models import ActivationRequest

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))
    code = "123-456-789"
    async with db.session() as s:
        await act.add_code(s, code=code, product="100Robux", instruction=None, robux_amount=100)
        await s.commit()
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=2, full_name="Test", username="test")
    msg.photo = [SimpleNamespace(file_id="photo_id")]
    cfg = SimpleNamespace(admin_ids=[3], is_admin=lambda uid: uid == 3)
    await flow.save_place_photo(msg, db, cfg)
    await state.update_data(code=code, product="100Robux")
    msg.text = "Player"
    await flow.msg_nick(msg, db, cfg, state)
    msg.answer_photo.assert_not_awaited()
    msg.from_user.id = 3
    await flow.save_place_photo(msg, db, cfg)
    msg.from_user.id = 2
    await flow.msg_nick(msg, db, cfg, state)
    assert msg.answer_photo.await_args.args == ("photo_id",)
    assert "Copy Start Place ID" in msg.answer_photo.await_args.kwargs["caption"]
    for msg.text in ["0", "abc", "https://example.com/games/123"]:
        await flow.msg_place_id(msg, db, cfg, state)
        assert await state.get_state() == flow.ActivateFlow.place_id.state
    monkeypatch.setattr(flow, "render", AsyncMock())
    await flow.cb_act_cancel(msg, cfg, state)
    assert await state.get_state() is None
    async with db.session() as s:
        assert (await act.find_code(s, code)).status == "free"
    await state.update_data(code=code, product="100Robux", nickname="Player")
    report = Mock(return_value=("ok", 1, 143))
    monkeypatch.setattr(roblox, "build_gamepass_report", report)
    msg.text = "https://www.roblox.com/games/123/My-Game"
    await flow.msg_place_id(msg, db, cfg, state)
    assert report.call_args.kwargs["start_place_id"] == "123"
    assert "roblox.com/games/123" in msg.bot.send_message.await_args.args[1]
    async with db.session() as s:
        assert (await s.get(ActivationRequest, 1)).place_id == "123"
        assert (await act.find_code(s, code)).status == "used"
    assert flow._PLACE_RE.fullmatch("123456789")


def test_only_selected_place(monkeypatch):
    import roblox.client as client
    monkeypatch.setattr(client, "get_user", lambda nick: {"id": 5})
    monkeypatch.setattr(client, "get_games", lambda uid: [
        {"id": 1, "rootPlace": {"id": 101}}, {"id": 2, "rootPlace": {"id": 102}},
    ])
    calls = []
    monkeypatch.setattr(client, "get_universe_passes", lambda uid: calls.append(uid))
    client.build_gamepass_report("Player", start_place_id="102")
    report, _, _ = client.build_gamepass_report("Player", start_place_id="103")
    assert calls == [2]
    assert "вручную" in report
