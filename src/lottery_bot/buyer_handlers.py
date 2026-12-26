"""Buyer-facing Telegram handlers: onboarding, ticket grid, and checkout form."""

from __future__ import annotations

import logging

from telegram import Update
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from lottery_bot.config import Settings
from lottery_bot.db import LotteryDatabase, StateError
from lottery_bot.formatting import (
    format_lottery_overview,
    format_money,
    format_prize_tiers,
    format_request_for_admin,
)
from lottery_bot.keyboards import (
    PAGE_SIZE,
    build_buyer_home_keyboard,
    build_request_review_keyboard,
    build_ticket_controls_keyboard,
    build_ticket_grid_keyboard,
)
from lottery_bot.models import LotteryStatus
from lottery_bot.validators import (
    ValidationError,
    validate_account_number,
    validate_base_in,
    validate_full_name,
    validate_telegram_username,
)

logger = logging.getLogger(__name__)

(
    CHECKOUT_NAME,
    CHECKOUT_BASE_IN,
    CHECKOUT_ACCOUNT,
    CHECKOUT_USERNAME,
    CHECKOUT_SCREENSHOT,
) = range(5)

BOT_INTRO = (
    "Welcome to the University Lottery Bot—your quick and transparent way to "
    "browse available tickets, register, submit payment proofs, and track live draws."
)

BUYER_HELP_TEXT = (
    "🎟️ University Lottery Bot Commands:\n"
    "/start - View active lottery & open main menu\n"
    "/tickets - Browse available ticket numbers (5×20 grid per 100 tickets)\n"
    "/my - View your confirmed tickets & pending requests\n"
    "/help - Show help\n"
    "/cancel - Cancel the current checkout form"
)


def _deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[LotteryDatabase, Settings]:
    return context.bot_data["db"], context.bot_data["settings"]


def _selected_tickets(context: ContextTypes.DEFAULT_TYPE) -> set[int]:
    return context.user_data.setdefault("selected_tickets", set())


def _build_home_message(db: LotteryDatabase, settings: Settings) -> tuple[str, bool]:
    lottery = db.get_active_lottery()
    if lottery:
        prizes = db.get_prize_tiers(lottery.lottery_id)
        counts = db.get_ticket_counts(lottery.lottery_id)
        text = (
            f"{BOT_INTRO}\n\n"
            + format_lottery_overview(lottery, prizes, counts, settings.currency_symbol)
        )
        return text, True

    latest = db.get_latest_lottery()
    if latest and latest.status in {LotteryStatus.SOLD_OUT, LotteryStatus.ARCHIVED}:
        prizes = db.get_prize_tiers(latest.lottery_id)
        return (
            f"{BOT_INTRO}\n\n"
            f"🎟️ {latest.title} is currently {latest.status.value}.\n\n"
            f"🏆 Prizes & Winners:\n{format_prize_tiers(prizes)}",
            False,
        )

    return (
        f"{BOT_INTRO}\n\n"
        "There is no open lottery right now. Please check back soon or watch for announcements.",
        False,
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start: register user, show banner if any, and display active lottery."""
    if not update.message or not update.effective_user:
        return

    db, settings = _deps(context)
    user = update.effective_user
    db.register_user(user.id, user.username, user.first_name)

    lottery = db.get_active_lottery()
    if lottery and lottery.banner_file_id:
        await update.message.reply_photo(
            photo=lottery.banner_file_id,
            caption=f"🎟️ {lottery.title}",
        )

    text, has_open = _build_home_message(db, settings)
    await update.message.reply_text(
        text,
        reply_markup=build_buyer_home_keyboard(has_open_lottery=has_open),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /help."""
    if update.message:
        await update.message.reply_text(BUYER_HELP_TEXT)


async def tickets_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /tickets: open the 5x20 available ticket grid and 100-ticket log controls."""
    if not update.message:
        return

    db, settings = _deps(context)
    lottery = db.get_active_lottery()
    if not lottery:
        await update.message.reply_text("No open lottery is available right now.")
        return

    await _clear_grid_message(context, update.message.chat_id)
    rendered = _render_ticket_browser(db, settings, _selected_tickets(context), page=0)
    if not rendered:
        await update.message.reply_text("No open lottery is available right now.")
        return

    grid_text, grid_markup, controls_text, controls_markup, _, _ = rendered
    grid_msg = await update.message.reply_text(grid_text, reply_markup=grid_markup)
    ctrl_msg = await update.message.reply_text(controls_text, reply_markup=controls_markup)
    context.user_data["grid_message_id"] = grid_msg.message_id
    context.user_data["controls_message_id"] = ctrl_msg.message_id


async def my_tickets_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /my: display user's confirmed tickets and recent requests."""
    if not update.message or not update.effective_user:
        return

    db, settings = _deps(context)
    text = _build_my_tickets_text(db, settings, update.effective_user.id)
    await update.message.reply_text(text)


def _build_my_tickets_text(
    db: LotteryDatabase, settings: Settings, telegram_user_id: int
) -> str:
    lottery = db.get_active_lottery() or db.get_latest_lottery()
    if not lottery:
        return "No lotteries found yet."

    tickets = db.get_user_tickets(lottery.lottery_id, telegram_user_id)
    requests = db.get_user_requests(lottery.lottery_id, telegram_user_id)

    lines = [f"🧾 Your Status for: {lottery.title}\n"]
    if tickets:
        ids = ", ".join(f"#{t.ticket_id}" for t in tickets)
        lines.append(f"✅ Confirmed Tickets ({len(tickets)}): {ids}")
    else:
        lines.append("✅ Confirmed Tickets: None yet")

    if requests:
        lines.append("\n📋 Recent Requests:")
        for req in requests[:5]:
            ids = ", ".join(f"#{tid}" for tid in req.requested_ticket_ids)
            total = format_money(req.expected_amount, settings.currency_symbol)
            reason = f" ({req.reject_reason})" if req.reject_reason else ""
            lines.append(
                f"• Req #{req.request_id}: {ids} — {total} [{req.status.value}]{reason}"
            )

    return "\n".join(lines)


def _render_ticket_browser(
    db: LotteryDatabase,
    settings: Settings,
    selected: set[int],
    page: int,
):
    lottery = db.get_active_lottery()
    if not lottery:
        return None

    tickets = db.get_tickets(lottery.lottery_id)
    available_ids = {t.ticket_id for t in tickets if t.status.value == "AVAILABLE"}
    selected.intersection_update(available_ids)

    counts = db.get_ticket_counts(lottery.lottery_id)
    grid_markup, clamped_page, total_pages = build_ticket_grid_keyboard(
        tickets=tickets,
        selected_ids=selected,
        page=page,
    )
    controls_markup, _, _ = build_ticket_controls_keyboard(
        total_tickets=len(tickets),
        selected_ids=selected,
        page=clamped_page,
        ticket_price=lottery.ticket_price,
        currency=settings.currency_symbol,
    )

    r_start = clamped_page * PAGE_SIZE + 1
    r_end = min((clamped_page + 1) * PAGE_SIZE, len(tickets))
    price_str = format_money(lottery.ticket_price, settings.currency_symbol)

    grid_text = (
        f"🎟️ {lottery.title} — Tickets {r_start}-{r_end} (Log {clamped_page + 1}/{total_pages})\n"
        f"Legend: # = Available | ✅ = Selected | ⏳ = Pending | ❌ = Sold"
    )

    if selected:
        sel_list = ", ".join(f"#{tid}" for tid in sorted(selected))
        total_due = format_money(len(selected) * lottery.ticket_price, settings.currency_symbol)
        sel_line = f"\n✅ Selected ({len(selected)}): {sel_list}\n💵 Total Due: {total_due}"
    else:
        sel_line = "\nTap ticket numbers above to select, or pick a 100-ticket range below."

    controls_text = (
        f"📊 Ticket Log {r_start}-{r_end} | Available: {counts.available}/{counts.total} "
        f"| Price: {price_str} each"
        f"{sel_line}"
    )
    return grid_text, grid_markup, controls_text, controls_markup, clamped_page, total_pages


async def _clear_grid_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int | None) -> None:
    grid_msg_id = context.user_data.pop("grid_message_id", None)
    context.user_data.pop("controls_message_id", None)
    if isinstance(grid_msg_id, int) and isinstance(chat_id, int):
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=grid_msg_id)
        except Exception:
            pass


async def _safe_edit_query(query, text: str, reply_markup=None) -> None:
    try:
        await query.edit_message_text(text, reply_markup=reply_markup)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


async def _safe_edit_by_id(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int | None,
    message_id: int | None,
    text: str,
    reply_markup=None,
) -> bool:
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return False
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=reply_markup,
        )
        return True
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return True
        return False
    except Exception:
        return False


async def buyer_callback_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle buyer inline navigation and ticket selection callbacks."""
    query = update.callback_query
    if not query or not query.data:
        return

    db, settings = _deps(context)
    data = query.data
    parts = data.split(":")
    chat_id = query.message.chat_id if query.message else None

    if data == "buyer:home":
        await query.answer()
        await _clear_grid_message(context, chat_id)
        text, has_open = _build_home_message(db, settings)
        await _safe_edit_query(
            query,
            text,
            reply_markup=build_buyer_home_keyboard(has_open_lottery=has_open),
        )
        return

    if data == "buyer:my":
        await query.answer()
        await _clear_grid_message(context, chat_id)
        uid = update.effective_user.id if update.effective_user else 0
        text = _build_my_tickets_text(db, settings, uid)
        lottery = db.get_active_lottery()
        await _safe_edit_query(
            query,
            text,
            reply_markup=build_buyer_home_keyboard(has_open_lottery=lottery is not None),
        )
        return

    if parts[1] == "browse":
        await query.answer()
        page = int(parts[2])
        rendered = _render_ticket_browser(db, settings, _selected_tickets(context), page)
        if not rendered:
            await _clear_grid_message(context, chat_id)
            await _safe_edit_query(
                query,
                "This lottery is no longer open.",
                reply_markup=build_buyer_home_keyboard(has_open_lottery=False),
            )
            return

        grid_text, grid_markup, controls_text, controls_markup, _, _ = rendered
        grid_msg_id = context.user_data.get("grid_message_id")
        ctrl_msg_id = context.user_data.get("controls_message_id")
        is_controls_msg = (
            query.message is not None
            and isinstance(ctrl_msg_id, int)
            and query.message.message_id == ctrl_msg_id
        )

        if is_controls_msg and await _safe_edit_by_id(
            context, chat_id, grid_msg_id, grid_text, grid_markup
        ):
            await _safe_edit_query(query, controls_text, reply_markup=controls_markup)
            return

        if query.message is not None:
            await _clear_grid_message(context, chat_id)
            grid_msg = await query.message.reply_text(grid_text, reply_markup=grid_markup)
            ctrl_msg = await query.message.reply_text(
                controls_text, reply_markup=controls_markup
            )
            context.user_data["grid_message_id"] = grid_msg.message_id
            context.user_data["controls_message_id"] = ctrl_msg.message_id
            try:
                await query.message.delete()
            except Exception:
                pass
        return

    if parts[1] == "clear":
        await query.answer("Selection cleared.")
        page = int(parts[2])
        _selected_tickets(context).clear()
        rendered = _render_ticket_browser(db, settings, _selected_tickets(context), page)
        if not rendered:
            await _clear_grid_message(context, chat_id)
            await _safe_edit_query(
                query,
                "This lottery is no longer open.",
                reply_markup=build_buyer_home_keyboard(has_open_lottery=False),
            )
            return
        grid_text, grid_markup, controls_text, controls_markup, _, _ = rendered
        await _safe_edit_by_id(
            context,
            chat_id,
            context.user_data.get("grid_message_id"),
            grid_text,
            grid_markup,
        )
        await _safe_edit_query(query, controls_text, reply_markup=controls_markup)
        return

    if parts[1] == "taken":
        tid = int(parts[2])
        await query.answer(f"Ticket #{tid} is already sold.", show_alert=True)
        return

    if parts[1] == "pending":
        tid = int(parts[2])
        await query.answer(
            f"Ticket #{tid} is temporarily locked pending admin review.",
            show_alert=True,
        )
        return

    if parts[1] == "toggle":
        tid = int(parts[2])
        page = int(parts[3])
        selected = _selected_tickets(context)

        lottery = db.get_active_lottery()
        if not lottery:
            await query.answer("This lottery is closed.", show_alert=True)
            return

        tickets = {t.ticket_id: t for t in db.get_tickets(lottery.lottery_id)}
        ticket = tickets.get(tid)
        if not ticket or ticket.status.value != "AVAILABLE":
            selected.discard(tid)
            await query.answer(f"Ticket #{tid} is no longer available.", show_alert=True)
        elif tid in selected:
            selected.remove(tid)
            await query.answer(f"Removed #{tid}")
        else:
            selected.add(tid)
            await query.answer(f"Selected #{tid}")

        rendered = _render_ticket_browser(db, settings, selected, page)
        if not rendered:
            return
        grid_text, grid_markup, controls_text, controls_markup, _, _ = rendered
        await _safe_edit_query(query, grid_text, reply_markup=grid_markup)
        await _safe_edit_by_id(
            context,
            chat_id,
            context.user_data.get("controls_message_id"),
            controls_text,
            controls_markup,
        )


# ----------------------------------------------------------------------
# Step-by-Step Checkout Form (ConversationHandler)
# ----------------------------------------------------------------------


async def checkout_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start buyer checkout after validating selected tickets are still AVAILABLE."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    db, settings = _deps(context)
    chat_id = query.message.chat_id if query.message else None
    selected = sorted(_selected_tickets(context))
    if not selected:
        await query.answer("Please select at least one ticket first.", show_alert=True)
        return ConversationHandler.END

    lottery = db.get_active_lottery()
    if not lottery:
        await query.answer("Lottery is no longer open.", show_alert=True)
        return ConversationHandler.END

    tickets = {t.ticket_id: t for t in db.get_tickets(lottery.lottery_id)}
    unavailable = [
        tid for tid in selected if tid not in tickets or tickets[tid].status.value != "AVAILABLE"
    ]
    if unavailable:
        for tid in unavailable:
            _selected_tickets(context).discard(tid)
        await query.answer(
            "Some tickets were just claimed: " + ", ".join(f"#{t}" for t in unavailable),
            show_alert=True,
        )
        rendered = _render_ticket_browser(db, settings, _selected_tickets(context), 0)
        if rendered:
            grid_text, grid_markup, controls_text, controls_markup, _, _ = rendered
            await _safe_edit_by_id(
                context,
                chat_id,
                context.user_data.get("grid_message_id"),
                grid_text,
                grid_markup,
            )
            await _safe_edit_query(query, controls_text, reply_markup=controls_markup)
        return ConversationHandler.END

    await query.answer()
    await _clear_grid_message(context, chat_id)
    total_due = format_money(len(selected) * lottery.ticket_price, settings.currency_symbol)
    sel_str = ", ".join(f"#{tid}" for tid in selected)
    context.user_data["checkout"] = {
        "lottery_id": lottery.lottery_id,
        "ticket_ids": selected,
    }

    await _safe_edit_query(
        query,
        f"💳 Checkout Started\n"
        f"Tickets ({len(selected)}): {sel_str}\n"
        f"Total Payment Due: {total_due}\n"
        f"Payment Account:\n{lottery.payment_account}\n\n"
        f"Step 1 — Please enter your Full Name (or /cancel):"
    )
    return CHECKOUT_NAME


async def checkout_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.text:
        return CHECKOUT_NAME
    try:
        full_name = validate_full_name(update.message.text)
    except ValidationError as exc:
        await update.message.reply_text(f"⚠️ {exc}\nPlease re-enter your Full Name:")
        return CHECKOUT_NAME

    context.user_data["checkout"]["full_name"] = full_name
    await update.message.reply_text(
        "Step 2 — Where are you based? (e.g., AASTU):"
    )
    return CHECKOUT_BASE_IN


async def checkout_receive_base_in(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not update.message or not update.message.text:
        return CHECKOUT_BASE_IN
    try:
        base_in = validate_base_in(update.message.text)
    except ValidationError as exc:
        await update.message.reply_text(
            f"⚠️ {exc}\nPlease re-enter where you are based (e.g., AASTU):"
        )
        return CHECKOUT_BASE_IN

    context.user_data["checkout"]["base_in"] = base_in
    await update.message.reply_text(
        "Step 3 — Enter your Account of Payment (the account you paid from):"
    )
    return CHECKOUT_ACCOUNT


async def checkout_receive_account(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not update.message or not update.message.text:
        return CHECKOUT_ACCOUNT
    try:
        account_number = validate_account_number(update.message.text)
    except ValidationError as exc:
        await update.message.reply_text(
            f"⚠️ {exc}\nPlease re-enter your Account of Payment:"
        )
        return CHECKOUT_ACCOUNT

    context.user_data["checkout"]["account_number"] = account_number
    user = update.effective_user
    if user and user.username:
        username = user.username.lstrip("@")
        context.user_data["checkout"]["telegram_username"] = username
        await update.message.reply_text(
            f"Telegram Username detected: @{username}\n\n"
            f"Final Step — Upload a photo of your Payment Screenshot (send as an Image/Photo):"
        )
        return CHECKOUT_SCREENSHOT

    await update.message.reply_text(
        "Step 4 — Enter your Telegram Username (e.g., @username):"
    )
    return CHECKOUT_USERNAME


async def checkout_receive_username(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not update.message or not update.message.text:
        return CHECKOUT_USERNAME
    try:
        username = validate_telegram_username(update.message.text)
    except ValidationError as exc:
        await update.message.reply_text(
            f"⚠️ {exc}\nPlease re-enter your Telegram Username (e.g., @username):"
        )
        return CHECKOUT_USERNAME

    context.user_data["checkout"]["telegram_username"] = username
    await update.message.reply_text(
        "Final Step — Upload a photo of your Payment Screenshot (send as an Image/Photo):"
    )
    return CHECKOUT_SCREENSHOT


async def checkout_invalid_screenshot(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if update.message:
        await update.message.reply_text(
            "⚠️ Payment screenshot must be uploaded as a Photo/Image.\n"
            "Please upload the screenshot photo now (or send /cancel):"
        )
    return CHECKOUT_SCREENSHOT


async def checkout_receive_screenshot(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not update.message or not update.message.photo or not update.effective_user:
        return CHECKOUT_SCREENSHOT

    db, settings = _deps(context)
    checkout = context.user_data.get("checkout", {})
    screenshot_file_id = update.message.photo[-1].file_id
    user = update.effective_user
    telegram_username = checkout.get("telegram_username") or user.username

    try:
        req = db.create_purchase_request(
            lottery_id=checkout["lottery_id"],
            telegram_user_id=user.id,
            telegram_username=telegram_username,
            ticket_ids=checkout["ticket_ids"],
            full_name=checkout["full_name"],
            base_in=checkout["base_in"],
            account_number=checkout["account_number"],
            screenshot_file_id=screenshot_file_id,
        )
    except StateError as exc:
        context.user_data.pop("checkout", None)
        _selected_tickets(context).clear()
        await update.message.reply_text(
            f"❌ Could not lock tickets: {exc}\n"
            f"Use /tickets to select currently available numbers."
        )
        return ConversationHandler.END

    context.user_data.pop("checkout", None)
    _selected_tickets(context).clear()

    lottery = db.get_lottery(req.lottery_id)
    tickets_str = ", ".join(f"#{tid}" for tid in req.requested_ticket_ids)
    total_str = format_money(req.expected_amount, settings.currency_symbol)
    lock_note = (
        f" Tickets are held for {settings.pending_lock_minutes} minutes pending review."
        if settings.pending_lock_minutes > 0
        else ""
    )

    await update.message.reply_text(
        f"✅ Request #{req.request_id} Submitted!\n"
        f"Tickets: {tickets_str}\n"
        f"Expected Total: {total_str}\n"
        f"Status: PENDING_REVIEW.{lock_note}\n"
        f"You will receive confirmation here once the admin reviews your payment."
    )

    if lottery:
        caption = format_request_for_admin(req, lottery, settings.currency_symbol)
        try:
            await context.bot.send_photo(
                chat_id=settings.admin_user_id,
                photo=req.screenshot_file_id,
                caption=caption,
                reply_markup=build_request_review_keyboard(req.request_id),
            )
        except Exception:
            logger.exception("Failed to notify admin for request #%s", req.request_id)

    return ConversationHandler.END


async def cancel_buyer_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel checkout cleanly."""
    context.user_data.pop("checkout", None)
    if update.message:
        await update.message.reply_text(
            "Checkout cancelled. Your selection was not submitted. Use /tickets to browse again."
        )
    return ConversationHandler.END


def build_checkout_conversation_handler() -> ConversationHandler:
    """Construct the buyer checkout ConversationHandler."""
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(checkout_start, pattern=r"^buyer:checkout$")],
        states={
            CHECKOUT_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_receive_name)
            ],
            CHECKOUT_BASE_IN: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_receive_base_in)
            ],
            CHECKOUT_ACCOUNT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_receive_account)
            ],
            CHECKOUT_USERNAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_receive_username)
            ],
            CHECKOUT_SCREENSHOT: [
                MessageHandler(filters.PHOTO, checkout_receive_screenshot),
                MessageHandler(~filters.COMMAND, checkout_invalid_screenshot),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_buyer_flow)],
        allow_reentry=True,
    )
