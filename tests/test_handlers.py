"""Async handler tests for buyer and admin flows (requires pytest + python-telegram-bot)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.ext import ConversationHandler

from lottery_bot.admin_handlers import admin_callback_router, admin_command
from lottery_bot.buyer_handlers import (
    BOT_INTRO,
    CHECKOUT_ACCOUNT,
    CHECKOUT_BASE_IN,
    CHECKOUT_NAME,
    CHECKOUT_SCREENSHOT,
    CHECKOUT_USERNAME,
    buyer_callback_router,
    checkout_invalid_screenshot,
    checkout_receive_account,
    checkout_receive_base_in,
    checkout_receive_name,
    checkout_receive_screenshot,
    checkout_receive_username,
    checkout_start,
    start_command,
    tickets_command,
)
from lottery_bot.config import Settings
from lottery_bot.db import LotteryDatabase
from lottery_bot.keyboards import (
    build_ticket_controls_keyboard,
    build_ticket_grid_keyboard,
)
from lottery_bot.models import RequestStatus


def _make_context(db: LotteryDatabase, settings: Settings, user_data: dict | None = None) -> MagicMock:
    ctx = MagicMock()
    ctx.bot_data = {"db": db, "settings": settings}
    ctx.user_data = {} if user_data is None else user_data
    ctx.bot = MagicMock()
    ctx.bot.send_photo = AsyncMock()
    ctx.bot.send_message = AsyncMock()
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot.delete_message = AsyncMock()
    return ctx


def test_5x20_grid_and_100_ticket_log_ranges(tmp_path) -> None:
    db = LotteryDatabase(tmp_path / "grid.db", pending_lock_minutes=30)
    lottery = db.create_lottery(
        title="Uni 1000 Raffle",
        banner_file_id=None,
        total_tickets=1000,
        ticket_price=50.0,
        payment_account="CBE 1000",
        announcement="Live draw Friday",
        prize_tiers=[("1st", "Laptop")],
        open_immediately=True,
    )
    tickets = db.get_tickets(lottery.lottery_id)

    grid_markup, page, total_pages = build_ticket_grid_keyboard(
        tickets=tickets, selected_ids={5}, page=0
    )
    assert page == 0
    assert total_pages == 10
    assert len(grid_markup.inline_keyboard) == 20
    assert all(len(row) == 5 for row in grid_markup.inline_keyboard)
    assert sum(len(row) for row in grid_markup.inline_keyboard) == 100
    assert grid_markup.inline_keyboard[0][0].text == "1"
    assert grid_markup.inline_keyboard[19][4].text == "100"

    grid_last, page_last, _ = build_ticket_grid_keyboard(
        tickets=tickets, selected_ids=set(), page=9
    )
    assert page_last == 9
    assert grid_last.inline_keyboard[0][0].text == "901"
    assert grid_last.inline_keyboard[19][4].text == "1000"

    controls_markup, _, _ = build_ticket_controls_keyboard(
        total_tickets=1000,
        selected_ids={5},
        page=0,
        ticket_price=50.0,
        currency="ETB",
    )
    range_labels = [
        btn.text for row in controls_markup.inline_keyboard for btn in row
    ]
    assert "📍1-100" in range_labels
    assert "101-200" in range_labels
    assert "901-1000" in range_labels
    assert len(range_labels) <= 100


@pytest.mark.asyncio
async def test_buyer_checkout_and_admin_approve_flow(tmp_path) -> None:
    db = LotteryDatabase(tmp_path / "bot.db", pending_lock_minutes=30)
    settings = Settings(bot_token="123:test", admin_user_id=999, database_path=tmp_path / "bot.db")

    lottery = db.create_lottery(
        title="Mega Raffle",
        banner_file_id=None,
        total_tickets=5,
        ticket_price=15.0,
        payment_account="ACCT 123",
        announcement="Good luck!",
        prize_tiers=[("1st", "$100")],
        open_immediately=True,
    )

    buyer_ctx = _make_context(db, settings)

    # /start registers user and shows exact university intro
    msg_start = MagicMock()
    msg_start.reply_text = AsyncMock()
    await start_command(
        SimpleNamespace(
            message=msg_start,
            effective_user=SimpleNamespace(id=50, username="buyer1", first_name="Sam"),
        ),
        buyer_ctx,
    )
    assert 50 in db.get_all_user_ids()
    assert BOT_INTRO in msg_start.reply_text.call_args[0][0]

    # /tickets sends 5x20 grid + controls
    msg_tickets = MagicMock(chat_id=50)
    msg_tickets.reply_text = AsyncMock(
        side_effect=[SimpleNamespace(message_id=11), SimpleNamespace(message_id=12)]
    )
    await tickets_command(SimpleNamespace(message=msg_tickets), buyer_ctx)
    assert buyer_ctx.user_data["grid_message_id"] == 11
    assert buyer_ctx.user_data["controls_message_id"] == 12

    # Toggle ticket #2 and #4
    for tid in (2, 4):
        q = MagicMock()
        q.data = f"buyer:toggle:{tid}:0"
        q.answer = AsyncMock()
        q.edit_message_text = AsyncMock()
        q.message = SimpleNamespace(chat_id=50, message_id=11)
        await buyer_callback_router(SimpleNamespace(callback_query=q), buyer_ctx)
    assert buyer_ctx.user_data["selected_tickets"] == {2, 4}

    # Start checkout
    q_chk = MagicMock()
    q_chk.data = "buyer:checkout"
    q_chk.answer = AsyncMock()
    q_chk.edit_message_text = AsyncMock()
    q_chk.message = SimpleNamespace(chat_id=50, message_id=12)
    state = await checkout_start(SimpleNamespace(callback_query=q_chk), buyer_ctx)
    assert state == CHECKOUT_NAME

    # Invalid name retries same step
    bad_name_msg = MagicMock(text="1", reply_text=AsyncMock())
    assert (
        await checkout_receive_name(SimpleNamespace(message=bad_name_msg), buyer_ctx)
        == CHECKOUT_NAME
    )

    # Valid steps: Name -> Base in -> Payment Account -> (no Telegram username -> prompt) -> Screenshot
    name_msg = MagicMock(text="Sam Buyer", reply_text=AsyncMock())
    assert (
        await checkout_receive_name(SimpleNamespace(message=name_msg), buyer_ctx)
        == CHECKOUT_BASE_IN
    )

    base_msg = MagicMock(text="AASTU", reply_text=AsyncMock())
    assert (
        await checkout_receive_base_in(SimpleNamespace(message=base_msg), buyer_ctx)
        == CHECKOUT_ACCOUNT
    )

    acct_msg = MagicMock(text="SENDER-99", reply_text=AsyncMock())
    assert (
        await checkout_receive_account(
            SimpleNamespace(
                message=acct_msg,
                effective_user=SimpleNamespace(id=50, username=None),
            ),
            buyer_ctx,
        )
        == CHECKOUT_USERNAME
    )

    user_msg = MagicMock(text="@sam_aastu", reply_text=AsyncMock())
    assert (
        await checkout_receive_username(SimpleNamespace(message=user_msg), buyer_ctx)
        == CHECKOUT_SCREENSHOT
    )

    # Text instead of photo stays on screenshot step
    non_photo_msg = MagicMock(reply_text=AsyncMock())
    assert (
        await checkout_invalid_screenshot(SimpleNamespace(message=non_photo_msg), buyer_ctx)
        == CHECKOUT_SCREENSHOT
    )

    # Photo upload locks tickets and notifies admin with @username (not ID)
    photo_msg = MagicMock(
        photo=[SimpleNamespace(file_id="shot_file_99")],
        reply_text=AsyncMock(),
    )
    end_state = await checkout_receive_screenshot(
        SimpleNamespace(
            message=photo_msg,
            effective_user=SimpleNamespace(id=50, username=None),
        ),
        buyer_ctx,
    )
    assert end_state == ConversationHandler.END
    buyer_ctx.bot.send_photo.assert_awaited_once()
    admin_caption = buyer_ctx.bot.send_photo.call_args.kwargs["caption"]
    assert "AASTU" in admin_caption
    assert "@sam_aastu" in admin_caption
    assert "50" not in admin_caption  # numeric Telegram user ID is omitted

    pending = db.get_pending_requests(lottery.lottery_id)
    assert len(pending) == 1
    req_id = pending[0].request_id

    # Non-admin blocked from /admin
    non_admin_msg = MagicMock(reply_text=AsyncMock())
    await admin_command(
        SimpleNamespace(
            message=non_admin_msg,
            callback_query=None,
            effective_user=SimpleNamespace(id=50),
        ),
        buyer_ctx,
    )
    assert "Unauthorized" in non_admin_msg.reply_text.call_args[0][0]

    # Admin approves request: screenshot cleared in DB and photo message removed from chat
    admin_ctx = _make_context(db, settings)
    q_app = MagicMock()
    q_app.data = f"admin:approve:{req_id}"
    q_app.answer = AsyncMock()
    q_app.message = MagicMock(
        photo=[SimpleNamespace(file_id="shot_file_99")],
        delete=AsyncMock(),
        reply_text=AsyncMock(),
    )
    q_app.edit_message_caption = AsyncMock()

    await admin_callback_router(
        SimpleNamespace(callback_query=q_app, effective_user=SimpleNamespace(id=999)),
        admin_ctx,
    )
    approved = db.get_request(req_id)
    assert approved.status == RequestStatus.APPROVED
    assert approved.screenshot_file_id is None
    q_app.message.delete.assert_awaited_once()
    q_app.message.reply_text.assert_awaited_once()
    admin_ctx.bot.send_message.assert_awaited_once()
