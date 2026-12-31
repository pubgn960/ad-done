"""
Telegram Update Handlers for Telegram Email Image Delivery Bot.
Implements Two-Group Reply-Based Workflow, Privacy Protection (Exact Customer Message Copy without metadata),
Keyword-Based Order Detection (keywords.py), Caption Email Overrides, Wrong Details Workflow,
Duplicate Order Confirmation (Place Again / Cancel Inline Buttons), Edited Message Handling,
Ignore Super Admin & Delivery User Messages in Client Group, Silent Non-Reply/Unmatched Reply Handling in Loader Group,
Group Category Routing System (v1.2: Category A vs Category B with fixed Payment Review Group -1004441603990),
Multi-Loader Interactive Category B Approval System (/loaderadd, /loaderlist, /loaderremove, Accept/Reject buttons),
Category A Only Price Workflow in Client Group (Single Active Prompt, Strict Reply-Based Entry, Validation, '💰 Price: 15.5' / '💰 Price Updated: 30' new calculator messages),
Role-Based User Management (/user, /users), Telegram Reactions, and Admin Commands.
Utilizes global BOT_SETTINGS, AUTH_USERS_CACHE, CLIENT_GROUPS_CACHE, and LOADERS_CACHE for zero-database-query filtering.
Includes structured logging tags ([CLIENT], [LOADER], [DELIVERY], [REACTION], [DETECTOR], [SOURCE], [DELIVERY_GROUP], [AUTH], [CATEGORY], [PAYMENT], [LOADER_MGMT], [PRICE]).
"""

import io
import re
import os
import sys
import html
import shutil
import logging
from decimal import Decimal
from datetime import datetime, timezone
from typing import Dict, Any, Optional
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from telegram.error import TelegramError
from sqlalchemy import update as update_sql, select

from config import Config
from keywords import contains_order_keyword, is_calculation_summary
from email_parser import (
    extract_email,
    extract_order_id,
    extract_package,
    extract_valid_cp_package,
    validate_order_fields,
    validate_facebook_order,
    validate_activision_order,
    is_valid_phone_or_username,
    extract_last_email,
    extract_order_cp_packages,
    get_category_a_price
)
from media_collector import media_collector, user_session_manager
from delivery import deliver_order_by_id, deliver_images_for_email, deliver_confirmed_package_batch
from database import (
    BOT_SETTINGS,
    AUTH_USERS_CACHE,
    CLIENT_GROUPS_CACHE,
    LOADERS_CACHE,
    AsyncSessionLocal,
    get_current_settings,
    update_source_group,
    update_delivery_group,
    update_payment_review_group,
    set_client_group_category,
    remove_client_group_category,
    get_client_group_category,
    update_order_status,
    set_order_price_prompt,
    update_order_price,
    remove_source_group,
    remove_delivery_group,
    reset_groups,
    create_order,
    set_order_loader_message_id,
    clear_order_loader_assignment,
    get_order_by_id,
    get_pending_order_by_email,
    get_order_by_loader_msg_id,
    get_pending_orders,
    get_delivered_orders,
    get_all_orders_by_email,
    delete_orders_by_email,
    cancel_order,
    cancel_order_for_loader_issue,
    get_detailed_stats,
    export_orders_to_csv,
    get_db_file_path,
    dispose_engine,
    init_db,
    add_authorized_user,
    remove_authorized_user,
    get_all_authorized_users,
    add_loader,
    remove_loader_by_id,
    get_all_loaders,
    reload_loaders_cache,
    set_bot_active_status,
    get_category_a_prices,
    replace_category_a_prices,
    get_category_a_announcement_settings,
    replace_category_a_announcement_settings,
    post_category_a_ledger,
    get_client_ledger_balance,
    get_delivery_batch,
    update_delivery_batch_selection
)
from models import Order
from utils import (
    check_admin_permission,
    is_admin,
    is_super_admin,
    is_delivery_user,
    safe_set_message_reaction,
    get_uptime_str,
    get_memory_usage_mb,
    is_railway_environment,
    get_db_type_name
)

from smart_price_reader import parse_price_announcement
from order_parser import parse_order_v2

logger = logging.getLogger(__name__)

# Temporary memory state for interactive /loaderadd step-by-step wizard (user_id -> session dict)
LOADER_ADD_SESSION: Dict[int, Dict[str, Any]] = {}

# Temporary memory state for interactive price input workflow (order_id -> session dict)
PRICE_INPUT_SESSION: Dict[int, Dict[str, Any]] = {}

CATEGORY_A_PRICE_UPDATE_SESSION: Dict[int, Dict[str, Any]] = {}

# Cache for deduplicating status warning reply messages per media group (album)
WARNED_MEDIA_GROUPS: Dict[str, bool] = {}

# Resolve non-reply Category A media albums by the unique pending order email.
LOADER_MEDIA_ORDER_CACHE: Dict[str, int] = {}

# Last seen text/caption of Client Group messages: "chat_id:message_id" -> text (bounded)
SEEN_MESSAGE_TEXT: Dict[str, str] = {}


def remember_message_text(chat_id: int, message_id: int, text: str) -> None:
    """Stores the last seen text of a Client Group message (bounded to 2000 entries)."""
    SEEN_MESSAGE_TEXT[f"{chat_id}:{message_id}"] = text or ""
    if len(SEEN_MESSAGE_TEXT) > 2000:
        SEEN_MESSAGE_TEXT.pop(next(iter(SEEN_MESSAGE_TEXT)), None)


def is_genuine_edit(chat_id: int, message_id: int, new_text: str, edit_date: Any) -> bool:
    """
    Returns True only for real content edits.
    Reaction-triggered or other metadata-only updates (no edit_date, or text unchanged) return False.
    """
    if not edit_date:
        return False
    key = f"{chat_id}:{message_id}"
    previous = SEEN_MESSAGE_TEXT.get(key)
    if previous is not None and previous == (new_text or ""):
        return False
    SEEN_MESSAGE_TEXT[key] = new_text or ""
    return True


def should_suppress_media_group_warning(order_id: int, media_group_id: Optional[str], status: str) -> bool:
    """Returns True if a status warning reply has already been sent for this media group album."""
    if not media_group_id:
        return False
    key = f"{order_id}_{media_group_id}_{status}"
    if key in WARNED_MEDIA_GROUPS:
        return True
    WARNED_MEDIA_GROUPS[key] = True
    if len(WARNED_MEDIA_GROUPS) > 1000:
        first_key = next(iter(WARNED_MEDIA_GROUPS))
        WARNED_MEDIA_GROUPS.pop(first_key, None)
    return False


def validate_category_b_message(text: str, parsed_order: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Validate Category B by account email; CP is optional and may be unpriced."""
    login_method = parsed_order.get("login_method") or "Activision"
    email = parsed_order.get("email") or extract_email(text)
    # Facebook orders may use an international phone number instead of email.
    identifier = email
    if not identifier and str(login_method).lower() in {"facebook", "fb", "meta"}:
        identifier = parsed_order.get("phone") or parsed_order.get("username")
    if not identifier:
        return None

    package_items = extract_order_cp_packages(text)
    extracted_package = extract_valid_cp_package(text)
    if extracted_package:
        package_desc = extracted_package
    elif package_items:
        package_desc = " + ".join(
            item.get("formatted", f"{item.get('total_cp')} CP") for item in package_items
        )
    else:
        package_desc = "Email Only (CP Not Specified)"

    return {
        "email": identifier,
        "package": package_desc,
        "order_type": "package" if package_items or extracted_package else "identifier_only",
        "login_method": login_method,
        "packages": package_items,
    }


def is_valid_price_string(text: str) -> bool:
    """Validates price string: numeric integers or decimals, optionally preceded by $ (e.g. 15, 15.5, $80, $20.50)."""
    return bool(re.match(r'^\$?\d+(\.\d+)?$', text.strip()))


# ==========================================
# Two-Group Workflow Message Handlers
# ==========================================


async def paid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reset the current Category A client group's ledger to zero; Super Admin only."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return
    if not is_super_admin(user.id):
        return

    if chat.id not in CLIENT_GROUPS_CACHE or CLIENT_GROUPS_CACHE.get(chat.id) != "A":
        await message.reply_text("❌ /Paid sirf Category A Client Group mein use ho sakta hai.")
        return

    current_balance = Decimal(await get_client_ledger_balance(chat.id))
    adjustment = -current_balance
    ledger_id = -(int(update.update_id) + 1)
    result = await post_category_a_ledger(
        order_id=ledger_id,
        client_chat_id=chat.id,
        price_str=str(adjustment)
    )
    if not result:
        await message.reply_text("❌ Ledger reset nahi ho saka. Dobara try karein.")
        return

    await message.reply_text(
        "✅ Ledger marked as PAID.\n\n"
        f"Before: {result['before']}\n"
        f"Now: {result['now']}\n"
        f"Total: {result['total']}"
    )
    logger.info("[LEDGER] Super Admin marked Client Group %s as PAID; balance reset to zero.", chat.id)


async def manual_ledger_entry_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow only Super Admins to add (+) or deduct (-) Category A ledger amounts."""
    # Manual ledger adjustments are allowed only from a NEW Telegram message.
    # Reactions and edited-message updates must never be interpreted as + / - entries.
    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    if (
        message is None
        or update.edited_message is not None
        or getattr(update, "message_reaction", None) is not None
        or getattr(update, "message_reaction_count", None) is not None
        or chat is None
        or user is None
        or not is_super_admin(user.id)
    ):
        return

    is_client_group = (
        chat.id == BOT_SETTINGS.get("source_group_id")
        or chat.id in CLIENT_GROUPS_CACHE
    )
    if not is_client_group or CLIENT_GROUPS_CACHE.get(chat.id, "A") != "A":
        return

    content = message.caption or message.text or ""
    matches = re.findall(r"(?<![\w.])([+-])(\d+(?:\.\d{1,2})?)", content)
    if not matches:
        return

    amounts = [
        Decimal(value) if sign == "+" else -Decimal(value)
        for sign, value in matches
    ]
    amount_total = sum(amounts, Decimal("0.00"))

    # Telegram update_id is globally unique for this bot; negative IDs distinguish manual entries.
    ledger_id = -(int(update.update_id) + 1)
    result = await post_category_a_ledger(
        order_id=ledger_id,
        client_chat_id=chat.id,
        price_str=str(amount_total)
    )
    if not result:
        logger.warning("[LEDGER] Manual entry was not posted (duplicate or invalid).")
        return

    def money(value: Decimal) -> str:
        rendered = format(value.quantize(Decimal("0.01")), ".2f")
        return rendered[:-3] if rendered.endswith(".00") else rendered

    ledger_text = (
        f"💰 Adjustment: ${money(amount_total)}\n\n"
        f"Before: {result['before']}\n"
        f"Now: {result['now']}\n"
        f"Total: {result['total']}"
    )
    await context.bot.send_message(
        chat_id=chat.id,
        text=ledger_text,
        reply_to_message_id=message.message_id
    )
    logger.info("[LEDGER] Super Admin manual entry posted in Client Group %s: %s", chat.id, ledger_text)


async def source_group_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Monitors messages in Group 1 (Client Group).
    Validates group ID strictly using in-memory BOT_SETTINGS and CLIENT_GROUPS_CACHE without querying database.
    Ignores messages sent by Super Admins and Delivery Users.
    Routes orders according to Group Category:
    - Category A (Trusted Groups): Directly forwards to Loader Group.
    - Category B (Payment Required Groups): Routes to Payment Review Group (-1004441603990) for Accept / Reject inline buttons.
    """
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not chat:
        return

    # Check against in-memory BOT_SETTINGS and CLIENT_GROUPS_CACHE (Zero DB SELECT query)
    is_client_group = (chat.id == BOT_SETTINGS.get("source_group_id")) or (chat.id in CLIENT_GROUPS_CACHE)

    if not is_client_group:
        # Check if chat is a known Loader Group to avoid false warning logs
        is_known_loader = (chat.id == BOT_SETTINGS.get("delivery_group_id")) or any(
            l["group_id"] == chat.id for l in LOADERS_CACHE.values()
        )
        if is_known_loader:
            logger.debug(f"[CLIENT] Message in Loader Group {chat.id} ({chat.title}) ignored by Client Group handler.")
            return

        logger.debug(f"[CLIENT] Chat {chat.id} ({chat.title}) is not a registered Client Group. Ignored.")
        return

    # Check master Bot ON/OFF state
    if not BOT_SETTINGS.get("is_active", True):
        logger.info(f"[CLIENT] Bot is currently turned OFF. Message in chat {chat.id} ignored.")
        return

    # Diagnostic: record sender type so logs show whether bot-originated messages are received
    sender_is_bot = bool(user and user.is_bot)
    logger.info(
        f"[CLIENT] Message {message.message_id} received in chat {chat.id} "
        f"from {'BOT' if sender_is_bot else 'USER'} "
        f"{(user.username or user.id) if user else 'unknown'}"
    )

    # Ignore Super Admin & Delivery User Messages in Client Group
    user_id = user.id if user else None
    if user_id:
        if is_super_admin(user_id):
            logger.info(f"[CLIENT] Ignored Super Admin message. User ID: {user_id}")
            return
        if is_delivery_user(user_id):
            logger.info(f"[CLIENT] Ignored Delivery User message. User ID: {user_id}")
            return

    text_content = message.text or message.caption or ""
    if not text_content:
        logger.debug(f"[CLIENT] Message {message.message_id} in Client Group has no text/caption content.")
        return

    # Client cancellation request: must be a reply to their original order.
    if message.reply_to_message and text_content.strip().lower() in {"cancel", "cancel order", "please cancel", "cancel my order"}:
        reply_id = message.reply_to_message.message_id
        async with AsyncSessionLocal() as db_session:
            result = await db_session.execute(
                select(Order).where(
                    Order.client_chat_id == chat.id,
                    Order.original_message_id == reply_id
                ).order_by(Order.id.desc())
            )
            cancel_order_record = result.scalars().first()

        if not cancel_order_record:
            logger.info("[CLIENT] Cancel request did not match an order.")
            return
        if cancel_order_record.status in {"Cancelled", "Delivered"}:
            await message.reply_text(
                f"ℹ️ Order #{cancel_order_record.id} is already {cancel_order_record.status.lower()}."
            )
            return
        if not cancel_order_record.loader_message_id or not cancel_order_record.loader_group_id:
            await message.reply_text("⏳ Your cancellation request has been received. The team will review it.")
            logger.warning("[CLIENT] Cancel request has no forwarded loader message; cannot show loader buttons.")
            return

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ Cancel", callback_data=f"clientcancel_cancel:{cancel_order_record.id}"),
            InlineKeyboardButton("⏳ Order almost done — Wait", callback_data=f"clientcancel_wait:{cancel_order_record.id}")
        ]])
        await context.bot.send_message(
            chat_id=cancel_order_record.loader_group_id,
            text=(
                f"📢 <b>Client Requested For Cancel</b>\n\n"
                f"Client ne Order #{cancel_order_record.id} cancel karne ki request ki hai.\n"
                "Please choose an action:"
            ),
            reply_to_message_id=cancel_order_record.loader_message_id,
            reply_markup=keyboard,
            parse_mode="HTML"
        )
        await message.reply_text("📩 Your cancellation request has been sent to the loader. Please wait for confirmation.")
        logger.info(f"[CLIENT] Cancellation request forwarded for Order #{cancel_order_record.id}.")
        return

    remember_message_text(chat.id, message.message_id, text_content)

    # Filter out calculation summary messages (e.g. accounting bot updates)
    if is_calculation_summary(text_content):
        logger.info(f"[CLIENT] Calculation summary message ignored. Message ID: {message.message_id}")
        return

    # Smart Order Detection v2 parses the complete structured format and enforces
    # all four conditions in its own order_detected result. Keep the target bot's
    # established legacy validators as a compatibility path for existing customers
    # who submit the older compact "email + CP" format.
    category = CLIENT_GROUPS_CACHE.get(chat.id, "A")
    parsed_order = parse_order_v2(text_content, category=category)
    strict_detected = bool(parsed_order.get("order_detected"))

    if not strict_detected:
        logger.info(
            "[DETECTOR] Smart format incomplete (platform=%s identifier=%s credentials=%s package=%s); "
            "checking legacy format compatibility.",
            bool(parsed_order.get("login_method")),
            bool(parsed_order.get("email") or parsed_order.get("phone") or parsed_order.get("username")),
            bool(parsed_order.get("password") or parsed_order.get("recovery_codes")),
            bool(parsed_order.get("packages")),
        )

    # Category B permits email-only and unpriced-CP orders; Category A stays strict.
    if category == "B":
        validated = validate_category_b_message(text_content, parsed_order)
        if not validated:
            logger.info("[DETECTOR] Category B validation failed: no valid email in message %s.", message.message_id)
            return
        email = validated["email"]
        package_desc = validated["package"]
        login_method = validated["login_method"]
    else:
        validated = validate_order_fields(text_content)
        if not validated:
            logger.info("[DETECTOR] Category A validation failed for message %s.", message.message_id)
            return
        email = validated["email"]
        package_desc = validated["package"]
        login_method = validated.get("login_method", parsed_order.get("login_method") or "Activision")

    logger.info(f"[DETECTOR] Valid {login_method} {validated['order_type']} order detected: account={email}, package={package_desc}")
    logger.info(f"[PARSER] Package: {package_desc}")

    # Check Duplicate Pending Order
    existing_pending = await get_pending_order_by_email(email)
    if existing_pending:
        logger.info(f"[CLIENT] Duplicate pending order detected for email '{email}'. Prompting customer in Client Group.")
        dup_order = await create_order(
            email=email,
            client_chat_id=chat.id,
            original_message_id=message.message_id,
            package=package_desc,
            status="Duplicate_Pending",
            category=category
        )
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Place Again", callback_data=f"dup_confirm:{dup_order.id}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"dup_cancel:{dup_order.id}")
            ]
        ])
        warning_msg = (
            "⚠️ <b>Duplicate Order Detected</b>\n\n"
            "Would you like to place this order again, or was it sent by mistake?"
        )
        try:
            await message.reply_text(warning_msg, reply_markup=keyboard, parse_mode="HTML")
        except Exception as e:
            logger.exception(f"[CLIENT] Failed to send duplicate order prompt: {e}")
        return

    # Add 👍 reaction to ORIGINAL customer order message in Client Group
    reacted = await safe_set_message_reaction(
        bot=context.bot,
        chat_id=chat.id,
        message_id=message.message_id,
        emoji="👍",
        fallback_emoji=None,
        log_tag="[REACTION]"
    )
    if reacted:
        logger.info("[REACTION] 👍 Order received")
    else:
        logger.warning("Reaction not supported.")

    if category == "B":
        # Category B Workflow: Forward to Payment Review Group (-1004441603990) with Accept / Reject buttons
        order = await create_order(
            email=email,
            client_chat_id=chat.id,
            original_message_id=message.message_id,
            package=package_desc,
            status="Pending Approval",
            category="B"
        )

        payment_group_id = BOT_SETTINGS["payment_review_group_id"] or Config.PAYMENT_REVIEW_GROUP_ID
        if payment_group_id:
            try:
                try:
                    await context.bot.copy_message(
                        chat_id=payment_group_id,
                        from_chat_id=chat.id,
                        message_id=message.message_id
                    )
                except Exception as e_copy:
                    logger.exception(f"[PAYMENT] copy_message failed: {e_copy}")

                group_title = chat.title or "Client Group"
                card_msg = (
                    f"🟨 <b>NEW ORDER</b>\n\n"
                    f"<b>Order ID:</b> #{order.id}\n\n"
                    f"<b>Email:</b>\n{html.escape(order.email)}\n\n"
                    f"<b>Group:</b>\n{html.escape(group_title)}\n\n"
                    f"Choose an action."
                )
                keyboard = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("✅ Accept", callback_data=f"catb_accept:{order.id}"),
                        InlineKeyboardButton("❌ Reject", callback_data=f"catb_reject:{order.id}")
                    ]
                ])
                await context.bot.send_message(
                    chat_id=payment_group_id,
                    text=card_msg,
                    reply_markup=keyboard,
                    parse_mode="HTML"
                )
                logger.info(f"[PAYMENT] Order #{order.id} routed to Payment Review Group (-1004441603990).")
            except Exception as e:
                logger.exception(f"[PAYMENT] Failed to route Order #{order.id} to Payment Review Group: {e}")
        else:
            logger.warning(f"[PAYMENT] Order #{order.id} registered as Category B, but Payment Review Group is not configured yet!")

    else:
        # Category A Workflow: Forward directly to Loader Group, set status 'Pending'
        order = await create_order(
            email=email,
            client_chat_id=chat.id,
            original_message_id=message.message_id,
            package=package_desc,
            status="Pending",
            category="A",
            package_items=validated.get("packages")
        )

        loader_group_id = BOT_SETTINGS["delivery_group_id"]
        if loader_group_id:
            try:
                try:
                    forwarded_msg = await context.bot.copy_message(
                        chat_id=loader_group_id,
                        from_chat_id=chat.id,
                        message_id=message.message_id
                    )
                except Exception as e_copy:
                    logger.exception(f"copy_message failed: {e_copy}. Fallback to raw text send_message.")
                    forwarded_msg = await context.bot.send_message(
                        chat_id=loader_group_id,
                        text=text_content
                    )

                await set_order_loader_message_id(order.id, forwarded_msg.message_id, loader_group_id=loader_group_id)
                logger.info(f"[CLIENT] Order copied to Loader Group {loader_group_id} (Order #{order.id}, Loader Msg ID: {forwarded_msg.message_id})")
                logger.info("[DETECTOR] Order forwarded.")
            except Exception as e:
                logger.exception(f"[CLIENT] Failed to post Order #{order.id} to Loader Group {loader_group_id}: {e}")
        else:
            logger.warning(f"[CLIENT] Order #{order.id} registered, but Loader Group is not configured yet!")


async def edited_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Monitors edited messages in Group 1 (Client Group).
    When a normal customer edits their order message, informs the customer that the order will be placed manually.
    Ignores edits from Super Admins and Delivery Users.
    """
    message = update.edited_message or update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not chat:
        return

    is_client_group = (chat.id == BOT_SETTINGS["source_group_id"]) or (chat.id in CLIENT_GROUPS_CACHE)
    if not is_client_group:
        return

    user_id = user.id if user else None
    if user_id and (is_super_admin(user_id) or is_delivery_user(user_id)):
        return

    text_content = message.text or message.caption or ""
    if is_calculation_summary(text_content):
        logger.info(f"[CLIENT] Calculation summary edited message ignored. Message ID: {message.message_id}")
        return

    # Reactions and other non-edit updates must never trigger a reply.
    # A genuine edit carries edit_date and changes the text/caption we originally saw.
    if not is_genuine_edit(chat.id, message.message_id, text_content, getattr(message, "edit_date", None)):
        logger.debug(f"[CLIENT] Non-content update (e.g. reaction) on message {message.message_id} ignored.")
        return

    logger.info(f"[CLIENT] Customer edited message {message.message_id} in Client Group {chat.id}.")

    reply_text = "This order will be placed again manually wait for team"
    try:
        await message.reply_text(reply_text, reply_to_message_id=message.message_id)
        logger.info(f"[CLIENT] Sent manual placement notice to customer for edited message {message.message_id}.")
    except Exception as e:
        logger.exception(f"[CLIENT] Failed to send manual placement notice for edited message: {e}")


async def package_selection_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles package toggles, confirmation, and cancel-selection for Category A media batches."""
    query = update.callback_query
    if not query or not query.data:
        return
    user = query.from_user
    if not is_delivery_user(user.id if user else None):
        try:
            await query.answer("You are not authorized to select packages.", show_alert=True)
        except Exception:
            pass
        return
    try:
        await query.answer()
    except Exception:
        logger.exception("[PACKAGE] Failed to answer package selection callback")
    parts = query.data.split(":")
    if len(parts) < 2 or not parts[1].isdigit():
        return
    action, batch_id = parts[0], int(parts[1])
    batch = await get_delivery_batch(batch_id)
    if not batch or not batch.order or batch.order.category != "A":
        try:
            await query.edit_message_text("❌ Package selection not found.")
        except Exception:
            pass
        return
    if not query.message or query.message.chat.id != batch.loader_chat_id:
        try:
            await query.answer("This selection belongs to another loader chat.", show_alert=True)
        except Exception:
            pass
        return
    selected = list(batch.selected_package_ids or [])
    if action == "pkg_toggle":
        if len(parts) != 3 or not parts[2].isdigit() or batch.state != "selecting":
            return
        package_id = int(parts[2])
        package = next((item for item in batch.order.packages if item.id == package_id), None)
        if not package or package.status == "Delivered":
            return
        if package_id in selected:
            selected.remove(package_id)
        else:
            selected.append(package_id)
        updated = await update_delivery_batch_selection(batch_id, selected, "selecting")
        if updated and query.message:
            await query.edit_message_reply_markup(reply_markup=media_collector._package_selection_keyboard(
                batch_id, updated.order.packages, updated.selected_package_ids or []
            ))
        return
    if action == "pkg_cancel":
        updated = await update_delivery_batch_selection(batch_id, [], "selecting")
        if updated and query.message:
            await query.edit_message_reply_markup(reply_markup=media_collector._package_selection_keyboard(
                batch_id, updated.order.packages, []
            ))
        return
    if action == "pkg_confirm":
        if not selected or batch.state != "selecting":
            return
        updated = await update_delivery_batch_selection(batch_id, selected, "confirmed")
        if not updated:
            if query.message:
                await query.message.reply_text("⚠️ A selected package is already delivered or reserved by another batch.")
            return
        success = await deliver_confirmed_package_batch(context.bot, batch_id)
        if query.message:
            await query.edit_message_text(
                f"✅ <b>Delivery completed — Order #{updated.order_id}</b>" if success
                else f"⚠️ <b>Delivery not completed — Order #{updated.order_id}</b>\n\nPlease contact admin before retrying.",
                parse_mode="HTML"
            )
        return


async def duplicate_order_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles inline keyboard button callbacks for duplicate order confirmation (Place Again / Cancel).
    Executing 'Place Again' creates a brand new Order in database, generates a new Order ID,
    detects Group Category (A vs B), forwards order, saves loader_message_id, and edits warning message.
    """
    query = update.callback_query
    if not query or not query.data:
        return

    try:
        await query.answer()
    except Exception as e:
        logger.exception(f"[CLIENT] Failed to answer callback query: {e}")

    data = query.data
    if not data.startswith(("dup_confirm:", "dup_cancel:")):
        return

    action, order_id_str = data.split(":", 1)
    if not order_id_str.isdigit():
        return

    order_id = int(order_id_str)
    dup_order_record = await get_order_by_id(order_id)

    if not dup_order_record:
        try:
            await query.edit_message_text("❌ Order record not found.")
        except Exception as e:
            logger.exception(f"[CLIENT] Failed to edit message: {e}")
        return

    client_chat_id = dup_order_record.client_chat_id
    original_msg_id = dup_order_record.original_message_id
    email = dup_order_record.email
    package_desc = dup_order_record.package or ""

    if action == "dup_confirm":
        # Determine category first: Category B permits valid email or Facebook country-code phone without CP.
        category = CLIENT_GROUPS_CACHE.get(client_chat_id, "A") if client_chat_id else "A"
        validated_dup = None
        if category == "B":
            is_email = bool(extract_email(email or ""))
            is_country_phone = bool(re.fullmatch(r"\+\d{8,15}", (email or "").strip()))
            if is_email or is_country_phone:
                validated_dup = {
                    "email": email,
                    "package": package_desc or "Email Only (CP Not Specified)",
                    "order_type": "identifier_only",
                    "login_method": "Facebook" if is_country_phone else "Activision",
                    "packages": extract_order_cp_packages(package_desc),
                }
        else:
            # Category A shared strict validation remains unchanged.
            validated_dup = validate_order_fields(f"{email or ''} {package_desc or ''}")
            if not validated_dup:
                extracted_pkg = extract_valid_cp_package(package_desc)
                if email and is_valid_phone_or_username(email) and extracted_pkg:
                    validated_dup = {
                        "email": email,
                        "package": extracted_pkg,
                        "order_type": "double_cp" if "double cp" in extracted_pkg.lower() else "normal_cp",
                        "login_method": "Facebook",
                    }
        if not validated_dup:
            logger.warning(f"[CLIENT] Duplicate confirm blocked: invalid email/package on Order #{order_id}.")
            return
        email = validated_dup["email"]
        package_desc = validated_dup["package"]
        logger.info(f"[CLIENT] Customer pressed 'Place Again' for email '{email}'. Creating new Order...")

        if category == "B":
            # Create brand new Order with status 'Pending Approval'
            new_order = await create_order(
                email=email,
                client_chat_id=client_chat_id,
                original_message_id=original_msg_id,
                package=package_desc,
                status="Pending Approval",
                category="B"
            )
            payment_group_id = BOT_SETTINGS["payment_review_group_id"] or Config.PAYMENT_REVIEW_GROUP_ID
            if payment_group_id and client_chat_id and original_msg_id:
                try:
                    try:
                        await context.bot.copy_message(
                            chat_id=payment_group_id,
                            from_chat_id=client_chat_id,
                            message_id=original_msg_id
                        )
                    except Exception as e_copy:
                        logger.exception(f"[PAYMENT] copy_message failed for Place Again order: {e_copy}")

                    card_msg = (
                        f"🟨 <b>NEW ORDER</b>\n\n"
                        f"<b>Order ID:</b> #{new_order.id}\n\n"
                        f"<b>Email:</b>\n{html.escape(new_order.email)}\n\n"
                        f"<b>Group:</b>\nClient Group\n\n"
                        f"Choose an action."
                    )
                    keyboard = InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("✅ Accept", callback_data=f"catb_accept:{new_order.id}"),
                            InlineKeyboardButton("❌ Reject", callback_data=f"catb_reject:{new_order.id}")
                        ]
                    ])
                    await context.bot.send_message(
                        chat_id=payment_group_id,
                        text=card_msg,
                        reply_markup=keyboard,
                        parse_mode="HTML"
                    )
                    logger.info(f"[PAYMENT] New Order #{new_order.id} (Place Again) routed to Payment Review Group.")
                except Exception as e:
                    logger.exception(f"[PAYMENT] Failed to route Place Again Order #{new_order.id} to Payment Review Group: {e}")

        else:
            # Category A: Create brand new Order with status 'Pending'
            new_order = await create_order(
                email=email,
                client_chat_id=client_chat_id,
                original_message_id=original_msg_id,
                package=package_desc,
                status="Pending",
                category="A",
                package_items=validated_dup.get("packages") or extract_order_cp_packages(package_desc)
            )
            loader_group_id = BOT_SETTINGS.get("delivery_group_id")
            if loader_group_id and client_chat_id and original_msg_id:
                try:
                    forwarded_msg = await context.bot.copy_message(
                        chat_id=loader_group_id,
                        from_chat_id=client_chat_id,
                        message_id=original_msg_id
                    )
                    await set_order_loader_message_id(new_order.id, forwarded_msg.message_id, loader_group_id=loader_group_id)
                    logger.info(f"[CLIENT] New Order #{new_order.id} (Place Again) copied to Loader Group {loader_group_id} (Loader Msg ID: {forwarded_msg.message_id}).")
                except Exception as e:
                    logger.exception(f"[CLIENT] Failed to copy Place Again Order #{new_order.id} to Loader Group: {e}")

        # Add 👍 reaction to original customer order message
        if client_chat_id and original_msg_id:
            await safe_set_message_reaction(
                bot=context.bot,
                chat_id=client_chat_id,
                message_id=original_msg_id,
                emoji="👍",
                fallback_emoji=None,
                log_tag="[REACTION]"
            )

        # Edit duplicate message as required by spec:
        # ✅ New Order Created
        # Order #xxx
        edit_text = (
            f"✅ <b>New Order Created</b>\n"
            f"Order #{new_order.id}"
        )
        try:
            await query.edit_message_text(edit_text, parse_mode="HTML")
        except Exception as e:
            logger.exception(f"[CLIENT] Failed to edit duplicate message text: {e}")

    elif action == "dup_cancel":
        # Customer pressed ❌ Cancel
        await cancel_order(order_id)
        logger.info(f"[CLIENT] Duplicate Order #{order_id} cancelled by customer.")
        try:
            await query.edit_message_text("❌ Order cancelled.", parse_mode="HTML")
        except Exception as e:
            logger.exception(f"[CLIENT] Failed to edit cancelled message text: {e}")


# ==========================================
# Category A Only Price Workflow Handlers (CLIENT GROUP strictly)
# ==========================================

async def price_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles '💰 Price' and '✏️ Edit Price' inline button callbacks in Client Group.
    Enforces Bug 1 Fix: Single active price prompt per order (prevents duplicate prompt spam).
    """
    query = update.callback_query
    if not query or not query.data or not query.data.startswith(("price_set:", "price_edit:")):
        return

    user = update.effective_user
    if not user or not is_admin(user.id):
        try:
            await query.answer("⛔ Only authorized admins can set price.", show_alert=True)
        except Exception:
            pass
        return

    data = query.data
    parts = data.split(":")
    action = parts[0]

    if len(parts) < 2 or not parts[1].isdigit():
        return

    order_id = int(parts[1])
    order = await get_order_by_id(order_id)
    if not order or not order.client_chat_id:
        try:
            await query.answer("❌ Order not found.", show_alert=True)
        except Exception:
            pass
        return

    category = order.category or CLIENT_GROUPS_CACHE.get(order.client_chat_id, "A")
    if category != "A":
        try:
            await query.answer("⚠️ Price workflow is available only for Category A orders.", show_alert=True)
        except Exception:
            pass
        return

    # Check Bug 1 Fix - Prevent duplicate prompt spam:
    active_session = PRICE_INPUT_SESSION.get(order.id)
    is_waiting = bool(active_session or order.price_prompt_msg_id)

    if action == "price_set":
        if order.price:
            # Order already has a price, switch inline button to Edit Price
            try:
                await query.message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Edit Price", callback_data=f"price_edit:{order.id}")]])
                )
            except Exception:
                pass
            try:
                await query.answer("⚠️ Price is already set. Use 'Edit Price' to update.", show_alert=True)
            except Exception:
                pass
            return

        if is_waiting:
            try:
                await query.answer("⚠️ Please enter the price in the existing reply.", show_alert=True)
            except Exception:
                pass
            return

        # Check for automatic Category A price based on order package or Double CP combo
        normal_prices, double_prices = await get_category_a_prices()
        announcement = await get_category_a_announcement_settings()
        speed_prices = announcement.get("delivery_info", {}).get("_speed_prices", {})
        # Use an explicitly stored order speed when available; otherwise Fast is the default.
        selected_speed = str(getattr(order, "delivery_speed", None) or "Fast").title()
        selected_prices = speed_prices.get(selected_speed, {})
        if selected_prices:
            selected_prices = {int(cp): price for cp, price in selected_prices.items()}
            matched_price = get_category_a_price(order.package, selected_prices, double_prices)
            if not matched_price:
                matched_price = get_category_a_price(order.package, normal_prices, double_prices)
        else:
            matched_price = get_category_a_price(order.package, normal_prices, double_prices)
        if matched_price:
            new_price_text = f"💰 Price: {matched_price}"
            reply_target_id = order.original_message_id or query.message.message_id
            try:
                sent_price_msg = await context.bot.send_message(
                    chat_id=order.client_chat_id,
                    text=new_price_text,
                    reply_to_message_id=reply_target_id
                )
                logger.info(f"[PRICE] Calculator price message posted in Client Group: '{new_price_text}'")

                # Save order price & price_msg_id in DB
                await update_order_price(order.id, matched_price, price_msg_id=sent_price_msg.message_id)

                # Update inline button to ✏️ Edit Price
                try:
                    await query.message.edit_reply_markup(
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Edit Price", callback_data=f"price_edit:{order.id}")]])
                    )
                except Exception:
                    pass

                await query.answer(f"✅ Price set to {matched_price}")
                logger.info(f"[PRICE]\nOrder #{order.id}\nPrice set to {matched_price}")
                return
            except Exception as e:
                logger.exception(f"[PRICE] Failed to set automatic price: {e}")
                # Fall through to manual prompt if automatic send failed

        # Fallback to manual price entry
        try:
            prompt_msg = await context.bot.send_message(
                chat_id=order.client_chat_id,
                text="Enter order price:",
                reply_to_message_id=query.message.message_id
            )
            await set_order_price_prompt(order.id, prompt_msg.message_id)
            PRICE_INPUT_SESSION[order.id] = {
                "order_id": order.id,
                "chat_id": order.client_chat_id,
                "prompt_msg_id": prompt_msg.message_id,
                "button_msg_id": query.message.message_id,
                "is_edit": False,
                "created_at": datetime.now(timezone.utc)
            }
            await query.answer()
            logger.info(f"[PRICE] Prompted admin for Order #{order.id} price (Prompt Msg ID: {prompt_msg.message_id}).")
        except Exception as e:
            logger.exception(f"[PRICE] Failed to send price prompt: {e}")

    elif action == "price_edit":
        if is_waiting and active_session and active_session.get("is_edit"):
            try:
                await query.answer("⚠️ Please enter the price in the existing reply.", show_alert=True)
            except Exception:
                pass
            return

        # Reply to previous price message if available, otherwise button message
        reply_target_id = order.price_msg_id or query.message.message_id
        try:
            prompt_msg = await context.bot.send_message(
                chat_id=order.client_chat_id,
                text="Enter new price:",
                reply_to_message_id=reply_target_id
            )
            await set_order_price_prompt(order.id, prompt_msg.message_id)
            PRICE_INPUT_SESSION[order.id] = {
                "order_id": order.id,
                "chat_id": order.client_chat_id,
                "prompt_msg_id": prompt_msg.message_id,
                "button_msg_id": query.message.message_id,
                "is_edit": True,
                "created_at": datetime.now(timezone.utc)
            }
            await query.answer()
            logger.info(f"[PRICE] Prompted admin for Order #{order.id} price edit (Prompt Msg ID: {prompt_msg.message_id}).")
        except Exception as e:
            logger.exception(f"[PRICE] Failed to send price edit prompt: {e}")


async def price_input_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles admin text input for Category A Price setting and editing in Client Group.
    Enforces Bug 2 Fix: Entry MUST be a reply to the bot's prompt message ('Enter order price:' or 'Enter new price:').
    Ignores unreplied text or non-matching replies completely.
    """
    user = update.effective_user
    message = update.effective_message
    chat = update.effective_chat

    # Rule: Price entry must be sent strictly as a reply
    if not user or not message or not message.reply_to_message:
        return

    if not is_admin(user.id):
        return

    reply_to = message.reply_to_message
    reply_msg_id = reply_to.message_id

    # 1. Match reply_to.message_id against active price prompt message ID
    target_order_id = None
    session = None

    for oid, sess in list(PRICE_INPUT_SESSION.items()):
        if sess.get("prompt_msg_id") == reply_msg_id:
            target_order_id = oid
            session = sess
            break

    # DB fallback check if session lost after bot restart, or direct reply to price message
    if not target_order_id:
        async with AsyncSessionLocal() as db_sess:
            stmt = select(Order).where(
                (Order.price_prompt_msg_id == reply_msg_id) |
                (Order.price_msg_id == reply_msg_id)
            )
            res = await db_sess.execute(stmt)
            matched_order = res.scalar_one_or_none()
            if matched_order:
                target_order_id = matched_order.id
                session = {
                    "order_id": matched_order.id,
                    "chat_id": matched_order.client_chat_id,
                    "prompt_msg_id": reply_msg_id,
                    "button_msg_id": None,
                    "is_edit": bool(matched_order.price)
                }

    # Rule: If reply_to is NOT a price prompt message, ignore completely
    if not target_order_id or not session:
        return

    text = (message.text or "").strip()

    # Handle cancel command
    if text.startswith("/") or text.lower() in ("cancel", "exit"):
        PRICE_INPUT_SESSION.pop(target_order_id, None)
        if text.lower() in ("cancel", "exit"):
            await message.reply_text("❌ Price input cancelled.")
        return

    # Validate price format (e.g. 15, 15.5, 2500, 2999.99; reject abc, 15rs, price 20)
    if not is_valid_price_string(text):
        await message.reply_text("❌ Invalid price.\nPlease enter numbers only.")
        return

    order = await get_order_by_id(target_order_id)
    if not order:
        PRICE_INPUT_SESSION.pop(target_order_id, None)
        await message.reply_text(f"❌ Order #{target_order_id} not found.")
        return

    is_edit = session.get("is_edit", False) or bool(order.price)

    # 2. Save order.price = text
    # 3. Post a NEW message in Client Group for calculator bot
    if is_edit:
        new_price_text = f"💰 Price Updated: {text}"
        action_str = "updated to"
    else:
        new_price_text = f"💰 Price: {text}"
        action_str = "set to"

    reply_target_id = order.original_message_id or reply_msg_id

    try:
        sent_price_msg = await context.bot.send_message(
            chat_id=session["chat_id"],
            text=new_price_text,
            reply_to_message_id=reply_target_id
        )
        logger.info(f"[PRICE] Calculator price message posted in Client Group: '{new_price_text}'")

        # Save order price & price_msg_id in DB
        await update_order_price(order.id, text, price_msg_id=sent_price_msg.message_id)

    except Exception as e:
        logger.exception(f"[PRICE] Failed to post price message: {e}")
        return

    # 4. Change inline button on original button message to ✏️ Edit Price
    button_msg_id = session.get("button_msg_id")
    if button_msg_id:
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=session["chat_id"],
                message_id=button_msg_id,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Edit Price", callback_data=f"price_edit:{order.id}")]])
            )
        except Exception:
            pass

    # 5. Output required log format:
    # [PRICE]
    # Order #25
    # Price set to 15.5 (or Price updated to 30)
    logger.info(f"[PRICE]\nOrder #{order.id}\nPrice {action_str} {text}")

    # Remove active price session
    PRICE_INPUT_SESSION.pop(target_order_id, None)


# ==========================================
# Multi-Loader Category B Callback Handler
# ==========================================

async def category_b_approval_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles Multi-Loader Category B Inline Button Callbacks:
    - catb_reject:<order_id>
    - catb_accept:<order_id>
    - catb_select_loader:<order_id>:<loader_id>
    - catb_cancel:<order_id>
    """
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("catb_"):
        return

    try:
        await query.answer()
    except Exception as e:
        logger.exception(f"[PAYMENT] Failed to answer query: {e}")

    data = query.data
    parts = data.split(":")
    action = parts[0]

    if action == "catb_reject":
        if len(parts) < 2 or not parts[1].isdigit():
            return
        order_id = int(parts[1])

        await update_order_status(order_id, "Rejected")
        logger.info(f"[PAYMENT] Order #{order_id} rejected via button.")

        card_text = (
            f"❌ <b>Order Rejected</b>\n\n"
            f"<b>Order ID:</b> #{order_id}"
        )
        try:
            await query.edit_message_text(card_text, parse_mode="HTML")
        except Exception as e:
            logger.exception(f"[PAYMENT] Failed to edit rejected review card: {e}")

    elif action == "catb_accept":
        if len(parts) < 2 or not parts[1].isdigit():
            return
        order_id = int(parts[1])

        # Load loader information from DB if cache is empty
        if not LOADERS_CACHE:
            await reload_loaders_cache()

        loaders = list(LOADERS_CACHE.values())
        if not loaders:
            loaders = await get_all_loaders()

        buttons = []
        if not loaders and BOT_SETTINGS["delivery_group_id"]:
            buttons.append([InlineKeyboardButton("📦 Primary Loader", callback_data=f"catb_select_loader:{order_id}:primary")])
        else:
            for l in loaders:
                l_id = l["id"] if isinstance(l, dict) else l.id
                l_name = l["name"] if isinstance(l, dict) else l.loader_name
                buttons.append([InlineKeyboardButton(f"📦 {l_name}", callback_data=f"catb_select_loader:{order_id}:{l_id}")])

        buttons.append([InlineKeyboardButton("❌ Cancel", callback_data=f"catb_cancel:{order_id}")])
        keyboard = InlineKeyboardMarkup(buttons)

        select_text = (
            f"Select Loader\n\n"
            f"<b>Order ID:</b> #{order_id}"
        )
        try:
            await query.edit_message_text(select_text, reply_markup=keyboard, parse_mode="HTML")
        except Exception as e:
            logger.exception(f"[PAYMENT] Failed to edit Select Loader card: {e}")

    elif action == "catb_select_loader":
        if len(parts) < 3 or not parts[1].isdigit():
            return
        order_id = int(parts[1])
        loader_key = parts[2]

        order = await get_order_by_id(order_id)
        if not order:
            try:
                await query.edit_message_text(f"❌ Order #{order_id} not found.")
            except Exception as e:
                logger.exception(f"[LOADER] Failed to edit message: {e}")
            return

        # 1. Load loader information from DB if cache is empty
        if not LOADERS_CACHE:
            await reload_loaders_cache()

        target_group_id = None
        loader_name = "Loader Group"

        if loader_key == "primary":
            target_group_id = BOT_SETTINGS["delivery_group_id"]
            loader_name = BOT_SETTINGS["delivery_group_title"] or "Primary Loader"
        elif loader_key.isdigit():
            lid = int(loader_key)
            if lid in LOADERS_CACHE:
                target_group_id = LOADERS_CACHE[lid]["group_id"]
                loader_name = LOADERS_CACHE[lid]["name"]
            else:
                # Direct DB lookup fallback
                loaders = await get_all_loaders()
                for l in loaders:
                    if l.id == lid:
                        target_group_id = l.group_id
                        loader_name = l.loader_name
                        break

        logger.info(f"[LOADER]\nSelected Loader:\n{loader_name} (Group ID: {target_group_id})")

        if not target_group_id:
            logger.error(f"[LOADER]\nCopy Failed\nLoader Group for ID '{loader_key}' not found.")
            try:
                await query.edit_message_text(f"❌ Loader Group for ID '{loader_key}' not found.")
            except Exception as e:
                logger.exception(f"[LOADER] Failed to edit message: {e}")
            return

        # 2. Copy ORIGINAL customer message to selected loader group
        if order.client_chat_id and order.original_message_id:
            try:
                forwarded_msg = await context.bot.copy_message(
                    chat_id=target_group_id,
                    from_chat_id=order.client_chat_id,
                    message_id=order.original_message_id
                )
                logger.info(f"[LOADER]\nCopy Success\nOrder #{order.id} copied to Loader Group '{loader_name}' ({target_group_id}) with Loader Msg ID {forwarded_msg.message_id}.")

                # 3. Save loader_group_id, loader_message_id, and 4. status = Pending
                await set_order_loader_message_id(order.id, forwarded_msg.message_id, loader_group_id=target_group_id)
                await update_order_status(order.id, "Pending")
            except Exception as e:
                logger.exception(f"[LOADER]\nCopy Failed\nFailed to copy Order #{order.id} to Loader Group {target_group_id}: {e}")
                try:
                    await query.edit_message_text(f"❌ Failed to forward order to loader group: {e}")
                except Exception as e_edit:
                    logger.exception(f"[LOADER] Failed to edit error message: {e_edit}")
                return

        # 5. Edit review card:
        # ✅ Order Approved
        # Loader:
        # Pakistan Loader
        # Order #xxx
        success_text = (
            f"✅ <b>Order Approved</b>\n\n"
            f"<b>Loader:</b>\n{html.escape(loader_name)}\n\n"
            f"<b>Order #{order.id}</b>"
        )
        try:
            await query.edit_message_text(success_text, parse_mode="HTML")
        except Exception as e:
            logger.exception(f"[LOADER] Failed to edit review card: {e}")

    elif action == "catb_cancel":
        if len(parts) < 2 or not parts[1].isdigit():
            return
        order_id = int(parts[1])
        order = await get_order_by_id(order_id)

        if not order:
            return

        # Revert message back to initial Accept / Reject buttons
        card_msg = (
            f"🟨 <b>NEW ORDER</b>\n\n"
            f"<b>Order ID:</b> #{order.id}\n\n"
            f"<b>Email:</b>\n{html.escape(order.email)}\n\n"
            f"<b>Group:</b>\nClient Group\n\n"
            f"Choose an action."
        )
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Accept", callback_data=f"catb_accept:{order.id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"catb_reject:{order.id}")
            ]
        ])
        try:
            await query.edit_message_text(card_msg, reply_markup=keyboard, parse_mode="HTML")
        except Exception as e:
            logger.exception(f"[PAYMENT] Failed to edit cancelled review card: {e}")


async def client_cancel_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles loader decisions on a client's cancellation request."""
    query = update.callback_query
    if not query:
        return
    if not is_delivery_user(query.from_user.id):
        await query.answer("⛔ You are not authorized to decide this order.", show_alert=True)
        return
    await query.answer()

    action, order_id_text = query.data.split(":", 1)
    order_id = int(order_id_text)
    order = await get_order_by_id(order_id)
    if not order:
        await query.edit_message_text("❌ Order not found. Request closed.")
        return

    if action == "clientcancel_cancel":
        if order.status != "Cancelled":
            await cancel_order_for_loader_issue(order.id)

        # Apply the same negative reaction used by the loader-issue cancellation workflow.
        for reaction_chat_id, reaction_message_id, label in (
            (order.client_chat_id, order.original_message_id, "client original"),
            (getattr(order, "loader_group_id", None), getattr(order, "loader_message_id", None), "loader order card"),
        ):
            if reaction_chat_id and reaction_message_id:
                try:
                    await safe_set_message_reaction(
                        bot=context.bot, chat_id=reaction_chat_id,
                        message_id=reaction_message_id, emoji="👎",
                        fallback_emoji=None, log_tag="[REACTION]"
                    )
                except Exception:
                    logger.exception("[CLIENT_CANCEL] Failed to react to %s for Order #%s.", label, order.id)

        try:
            if order.client_chat_id and order.original_message_id:
                await context.bot.send_message(
                    chat_id=order.client_chat_id,
                    text=f"❌ Your cancellation request for Order #{order.id} has been approved. The order is cancelled.",
                    reply_to_message_id=order.original_message_id
                )
        except Exception as e:
            logger.exception(f"[CLIENT_CANCEL] Failed to notify client for Order #{order.id}: {e}")
        await query.edit_message_text(f"❌ Client cancellation approved. Order #{order.id} cancelled; further delivery blocked.")
        logger.info(f"[CLIENT_CANCEL] Loader approved client cancellation for Order #{order.id}.")
        return

    if action == "clientcancel_wait":
        await query.edit_message_text(
            f"⏳ Order #{order.id} is almost done. Loader selected Wait; order remains active."
        )
        try:
            if order.client_chat_id and order.original_message_id:
                await context.bot.send_message(
                    chat_id=order.client_chat_id,
                    text=f"⏳ Order #{order.id} is almost complete. The loader has asked you to wait.",
                    reply_to_message_id=order.original_message_id
                )
        except Exception as e:
            logger.exception(f"[CLIENT_CANCEL] Failed to notify client that Order #{order.id} remains active: {e}")
        logger.info(f"[CLIENT_CANCEL] Loader selected Wait for Order #{order.id}; client may request cancellation again.")
        return


async def move_order_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Return a loader order to Payment Review so an admin can reassign it."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return

    is_known_loader = chat.id == BOT_SETTINGS.get("delivery_group_id") or any(
        loader.get("group_id") == chat.id for loader in LOADERS_CACHE.values()
    )
    if not is_known_loader:
        return

    if not (is_delivery_user(user.id) or is_admin(user.id)):
        await message.reply_text("⛔ You are not authorized to move orders.")
        return

    reply_to = message.reply_to_message
    if not reply_to:
        await message.reply_text("⚠️ /move command ko loader ke original forwarded order message par reply karke chalayein.")
        return

    # Only the currently assigned loader card is accepted. Old/stale cards cannot move an order twice.
    order = await get_order_by_loader_msg_id(reply_to.message_id)
    if not order or order.loader_group_id != chat.id:
        await message.reply_text("❌ Is reply se koi active order match nahi hua. Current loader order card par reply karein.")
        return

    if order.status not in {"Pending", "Approved"}:
        await message.reply_text(f"⚠️ Order #{order.id} move nahi ho sakta. Current status: {order.status}.")
        return

    payment_group_id = BOT_SETTINGS.get("payment_review_group_id") or Config.PAYMENT_REVIEW_GROUP_ID
    if not payment_group_id:
        await message.reply_text("❌ Payment Group configured nahi hai. Pehle Payment Group mein /paymentgroup chalayein.")
        return

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📦 Select Loader", callback_data=f"catb_accept:{order.id}"),
        InlineKeyboardButton("❌ Cancel Order", callback_data=f"catb_reject:{order.id}")
    ]])
    try:
        await context.bot.send_message(
            chat_id=payment_group_id,
            text=(
                f"🔄 <b>ORDER RETURNED FROM LOADER</b>\n\n"
                f"<b>Order ID:</b> #{order.id}\n"
                f"<b>Account:</b> {html.escape(order.email)}\n"
                f"<b>Package:</b> {html.escape(order.package or 'N/A')}\n"
                f"<b>Previous Loader:</b> {html.escape(chat.title or str(chat.id))}\n\n"
                "Select another loader to continue."
            ),
            reply_markup=keyboard,
            parse_mode="HTML"
        )
    except Exception:
        logger.exception("[MOVE] Failed to return Order #%s to Payment Review Group.", order.id)
        await message.reply_text("❌ Order Payment Group mein wapas nahi bheja ja saka. Loader assignment abhi change nahi hui.")
        return

    await clear_order_loader_assignment(order.id)
    await update_order_status(order.id, "Pending")
    await safe_set_message_reaction(
        context.bot,
        chat.id,
        reply_to.message_id,
        emoji="👎",
        log_tag="[MOVE]"
    )
    await message.reply_text("Order Moved ✅")
    logger.info("[MOVE] Order #%s returned from loader group %s to Payment Review Group %s.", order.id, chat.id, payment_group_id)


async def delivery_group_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Monitors messages in Loader Groups.
    Validates group ID strictly using in-memory BOT_SETTINGS and LOADERS_CACHE without querying database.
    Enforces Role-Based Permission Check (User must have 'delivery' or 'admin' role).
    Validates that incoming text or media is sent strictly as a reply to a valid bot Order Message.
    Ignores non-reply messages and unmatched replies silently without sending error cards in chat.
    Supports Wrong Details Workflow ('wrong' text reply) and Caption Email Overrides.
    """
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not chat:
        return

    # Check against in-memory BOT_SETTINGS and LOADERS_CACHE (Zero DB SELECT query)
    is_known_loader = (chat.id == BOT_SETTINGS["delivery_group_id"]) or any(
        l["group_id"] == chat.id for l in LOADERS_CACHE.values()
    )

    if not is_known_loader:
        logger.debug(f"[LOADER] Ignored message in unconfigured chat {chat.id} ({chat.title}).")
        return

    # Filter out calculation summary messages (e.g. accounting bot updates)
    text_content = message.text or message.caption or ""
    if is_calculation_summary(text_content):
        logger.info(f"[LOADER] Calculation summary message ignored in Loader Group. Message ID: {message.message_id}")
        return

    # Role-Based Permission Check for Delivery Users
    user_id = user.id if user else None
    if not is_delivery_user(user_id):
        logger.warning(f"[LOADER] Unauthorized user {user_id} attempted to deliver order in Loader Group {chat.id}.")
        try:
            await message.reply_text("⛔ You are not authorized to deliver orders.")
        except Exception as e:
            logger.exception(f"[LOADER] Failed to send unauthorized delivery error notice: {e}")
        return

    reply_to = message.reply_to_message
    text_content = message.text or message.caption or ""
    is_media = bool(message.photo or (message.document and (message.document.mime_type or "").startswith("image/")))
    order = None

    if reply_to:
        # Preferred and safest route: reply directly to the bot's forwarded order card.
        order = await get_order_by_loader_msg_id(reply_to.message_id)
        if not order:
            reply_text = reply_to.text or reply_to.caption or ""
            order_id_from_text = extract_order_id(reply_text)
            if order_id_from_text:
                order = await get_order_by_id(order_id_from_text)
        if not order:
            logger.info("[LOADER] Ignored reply that does not match any active order.")
            return
    elif is_media:
        # Category A compatibility: some loaders send the delivery album with the
        # customer email as caption instead of replying to the forwarded order card.
        # Resolve only when exactly one pending Category A order for this loader group
        # matches the caption email. Cache the album match for caption-less album items.
        album_key = f"{chat.id}:{message.media_group_id}" if message.media_group_id else None
        cached_order_id = LOADER_MEDIA_ORDER_CACHE.get(album_key) if album_key else None
        if cached_order_id:
            order = await get_order_by_id(cached_order_id)
        else:
            email = extract_last_email(text_content)
            if not email:
                logger.info("[LOADER] Ignored non-reply media without a customer email caption.")
                return
            matching_orders = await get_all_orders_by_email(email)
            eligible = [
                candidate for candidate in matching_orders
                if candidate.category == "A"
                and candidate.status == "Pending"
                and candidate.loader_group_id == chat.id
            ]
            if len(eligible) != 1:
                logger.warning(
                    "[LOADER] Non-reply Category A media not routed: email matched %s pending orders in loader group %s.",
                    len(eligible), chat.id
                )
                return
            order = eligible[0]
            if album_key:
                if len(LOADER_MEDIA_ORDER_CACHE) >= 500:
                    LOADER_MEDIA_ORDER_CACHE.pop(next(iter(LOADER_MEDIA_ORDER_CACHE)), None)
                LOADER_MEDIA_ORDER_CACHE[album_key] = order.id
    else:
        logger.info("[LOADER] Ignored non-reply message.")
        return

    if not order:
        logger.info("[LOADER] Ignored media: matching order was not found.")
        return

    normalized_loader_text = re.sub(r"[^a-z0-9]+", " ", text_content.lower()).strip()

    client_chat_id = order.client_chat_id or BOT_SETTINGS["source_group_id"]
    original_message_id = order.original_message_id

    async def react_to_loader_and_client() -> None:
        # React to the loader's issue report.
        await safe_set_message_reaction(
            bot=context.bot, chat_id=chat.id, message_id=message.message_id,
            emoji="👎", fallback_emoji=None, log_tag="[REACTION]"
        )
        # Also react to AG Done's forwarded order card in the loader group.
        loader_order_message_id = getattr(order, "loader_message_id", None)
        loader_order_group_id = getattr(order, "loader_group_id", None)
        if loader_order_message_id:
            await safe_set_message_reaction(
                bot=context.bot, chat_id=loader_order_group_id or chat.id,
                message_id=loader_order_message_id,
                emoji="👎", fallback_emoji=None, log_tag="[REACTION]"
            )
        # And react to the customer's original order.
        if client_chat_id and original_message_id:
            await safe_set_message_reaction(
                bot=context.bot, chat_id=client_chat_id, message_id=original_message_id,
                emoji="👎", fallback_emoji=None, log_tag="[REACTION]"
            )

    # All loader issue reports cancel the order and block future delivery.
    async def cancel_and_notify_client(reason: str, copy_issue_image: bool = False) -> None:
        await cancel_order_for_loader_issue(order.id)
        if client_chat_id and original_message_id:
            try:
                if copy_issue_image:
                    await context.bot.copy_message(
                        chat_id=client_chat_id, from_chat_id=chat.id,
                        message_id=message.message_id,
                        caption=f"❌ Order cancelled due to {reason}. Please send a new order if you still need this service."
                    )
                else:
                    await context.bot.send_message(
                        chat_id=client_chat_id,
                        text=f"❌ Order cancelled due to {reason}. If you still need this service, please send a new order.",
                        reply_to_message_id=original_message_id
                    )
                await message.reply_text("✅ Client informed. Order cancelled; further delivery attempts will be blocked.")
            except Exception:
                logger.exception("[CLIENT] Cancellation notice failed for Order #%s", order.id)

    if "wrong password" in normalized_loader_text or "password wrong" in normalized_loader_text:
        await cancel_and_notify_client("wrong password")
        await react_to_loader_and_client()
        return

    if re.search(r"\b2\s*fa\b", normalized_loader_text):
        is_image = bool(message.photo or (message.document and (message.document.mime_type or "").startswith("image/")))
        await cancel_and_notify_client("2FA issue", copy_issue_image=is_image)
        await react_to_loader_and_client()
        return

    if re.search(r"\bno\s+event\b", normalized_loader_text):
        await cancel_and_notify_client("no event")
        await react_to_loader_and_client()
        return

    # Other loader "wrong" reports follow the same cancel-and-reorder rule.
    if "wrong" in normalized_loader_text:
        await cancel_and_notify_client("incorrect details")
        await react_to_loader_and_client()
        return

    if not is_media:
        return

    # Rule 3: Check Order Status (Duplicate Protection & State Check)
    if order.status in ("Delivered", "Cancelled", "Expired"):
        if should_suppress_media_group_warning(order.id, message.media_group_id, order.status):
            logger.info(f"[LOADER] Duplicate media group status warning suppressed for Order #{order.id} ({order.status}).")
            return

    if order.status == "Delivered":
        logger.info(f"[LOADER] Duplicate reply detected: Order #{order.id} is already Delivered.")
        try:
            await message.reply_text(
                "⚠️ This order has already been delivered.",
                reply_to_message_id=message.message_id
            )
        except Exception as e:
            logger.exception(f"[LOADER] Failed to send duplicate delivery notice: {e}")
        return

    if order.status == "Cancelled":
        logger.info(f"[LOADER] Reply failed: Order #{order.id} is Cancelled.")
        try:
            await message.reply_text(
                f"❌ Order #{order.id} has been cancelled.",
                reply_to_message_id=message.message_id
            )
        except Exception as e:
            logger.exception(f"[LOADER] Failed to send order cancelled notice: {e}")
        return

    if order.status == "Expired":
        logger.info(f"[LOADER] Reply failed: Order #{order.id} is Expired.")
        try:
            await message.reply_text(
                f"⏰ Order #{order.id} has expired (Pending Too Long).",
                reply_to_message_id=message.message_id
            )
        except Exception as e:
            logger.exception(f"[LOADER] Failed to send order expired notice: {e}")
        return

    logger.info(f"[LOADER] Processing media reply for Order #{order.id} (Email: '{order.email}')...")

    # Pass media to collector with caption text for email override processing
    await media_collector.add_reply_media_message(
        message=message,
        order_id=order.id,
        email=order.email,
        bot=context.bot,
        caption_text=text_content
    )


# ==========================================
# Multi-Loader Management Commands
# ==========================================

async def loaderadd_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles /loaderadd command. Supports direct arguments (/loaderadd <group_id> <name>)
    or step-by-step interactive wizard (/loaderadd -> Ask Group ID -> Ask Loader Name).
    """
    if not await check_admin_permission(update):
        return

    user = update.effective_user
    chat = update.effective_chat
    uid = user.id if user else None
    args = context.args or []

    if len(args) >= 2 and args[0].lstrip("-").isdigit():
        group_id = int(args[0])
        loader_name = " ".join(args[1:])
        await add_loader(group_id, loader_name)
        LOADER_ADD_SESSION.pop(uid, None)
        await update.effective_message.reply_text("✅ Loader Added Successfully")
        return

    # Interactive Step-by-Step wizard reserved strictly for this admin user
    if uid:
        LOADER_ADD_SESSION[uid] = {
            "step": 1,
            "chat_id": chat.id if chat else None,
            "created_at": datetime.now(timezone.utc)
        }
        await update.effective_message.reply_text("Send Loader Group ID")


async def loader_text_wizard_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles text input during interactive /loaderadd step-by-step wizard.
    Strictly restricted to the specific admin user who initiated /loaderadd.
    Silently bypasses all messages if user has no active wizard session.
    """
    user = update.effective_user
    message = update.effective_message
    chat = update.effective_chat

    # Rule 1 & 2: Immediately return without replying or consuming if no active session exists for user
    if not user or not message or user.id not in LOADER_ADD_SESSION:
        return

    session = LOADER_ADD_SESSION[user.id]

    # Rule 5: Match initiating chat context
    if chat and session.get("chat_id") and chat.id != session.get("chat_id"):
        return

    text = (message.text or "").strip()

    # Rule 4: Cancel wizard if admin issues a command or cancels
    if text.startswith("/") or text.lower() in ("cancel", "exit"):
        LOADER_ADD_SESSION.pop(user.id, None)
        logger.info(f"[LOADER_MGMT] Cancelled /loaderadd wizard for user {user.id}.")
        if text.lower() in ("cancel", "exit"):
            await message.reply_text("❌ Loader add wizard cancelled.")
        return

    # Rule 4: Timeout session after 5 minutes (300 seconds)
    created_at = session.get("created_at")
    if created_at and (datetime.now(timezone.utc) - created_at).total_seconds() > 300:
        LOADER_ADD_SESSION.pop(user.id, None)
        logger.info(f"[LOADER_MGMT] Timed out /loaderadd wizard for user {user.id}.")
        return

    step = session.get("step", 1)

    if step == 1:
        if not text.lstrip("-").isdigit():
            await message.reply_text("❌ Invalid Loader Group ID. Must be numeric (e.g. -1001234567890).")
            return

        session["group_id"] = int(text)
        session["step"] = 2
        await message.reply_text("Send Loader Name")
        return

    elif step == 2:
        group_id = session.get("group_id")
        loader_name = text

        if not group_id or not loader_name:
            await message.reply_text("❌ Error adding loader. Please try again with /loaderadd.")
            LOADER_ADD_SESSION.pop(user.id, None)
            return

        try:
            await add_loader(group_id, loader_name)
            await message.reply_text("✅ Loader Added Successfully")
        except Exception as e:
            logger.exception(f"[LOADER_MGMT] Failed to add loader: {e}")
            await message.reply_text(f"❌ Failed to add loader: {e}")
        finally:
            # Rule 4: Completely remove wizard state after completion
            LOADER_ADD_SESSION.pop(user.id, None)


async def loaderlist_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /loaderlist command showing all registered loaders."""
    if not await check_admin_permission(update):
        return

    loaders = await get_all_loaders()
    if not loaders:
        await update.effective_message.reply_text("Registered Loaders\n\nNone")
        return

    lines = ["Registered Loaders\n"]
    for idx, l in enumerate(loaders, 1):
        lines.append(f"{idx}.\n{l.loader_name}\n{l.group_id}\n")

    await update.effective_message.reply_text("\n".join(lines))


async def loaderremove_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /loaderremove <id> command."""
    if not await check_admin_permission(update):
        return

    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("⚠️ Usage: <code>/loaderremove 2</code>", parse_mode="HTML")
        return

    loader_id = int(context.args[0])
    removed = await remove_loader_by_id(loader_id)

    if removed:
        await update.effective_message.reply_text("✅ Loader Removed")
    else:
        await update.effective_message.reply_text(f"❌ Loader ID #{loader_id} not found.")


# ==========================================
# Loader Working Status Announcements (Category A only)
# ==========================================

async def loader_working_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Broadcast loader open/close status to Category A client groups only."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return

    if chat.id != BOT_SETTINGS.get("delivery_group_id") or not is_delivery_user(user.id):
        logger.warning("[LOADER_STATUS] Unauthorized status command from chat %s, user %s", chat.id, user.id)
        await message.reply_text("⛔ This command is only available to authorized loaders in the Loader Group.")
        return

    command = (message.text or "").split()[0].split("@")[0].lower()
    if command == "/close":
        announcement = (
            "🔴 <b>We are closed for today.</b>\n\n"
            "We will open in the morning. Thank you for your patience! ❤️"
        )
        status_label = "closed"
    elif command == "/open":
        announcement = (
            "🟢 <b>We are working now!</b>\n\n"
            "You can send your new orders. Thank you! ❤️"
        )
        status_label = "open"
    else:
        return

    client_group_ids = {
        group_id for group_id, category in CLIENT_GROUPS_CACHE.items()
        if category == "A"
    }
    source_group_id = BOT_SETTINGS.get("source_group_id")
    if source_group_id and CLIENT_GROUPS_CACHE.get(source_group_id, "A") == "A":
        client_group_ids.add(source_group_id)

    if not client_group_ids:
        await message.reply_text("⚠️ No Category A Client Groups are configured.")
        return

    sent = 0
    failed = 0
    for client_group_id in sorted(client_group_ids):
        try:
            await context.bot.send_message(
                chat_id=client_group_id,
                text=announcement,
                parse_mode="HTML"
            )
            sent += 1
        except TelegramError:
            failed += 1
            logger.exception("[LOADER_STATUS] Failed to send %s announcement to Category A group %s", status_label, client_group_id)

    await message.reply_text(
        f"✅ {status_label.capitalize()} announcement sent to {sent} Category A Client Group(s)."
        + (f"\n⚠️ Failed: {failed}" if failed else "")
    )
    logger.info("[LOADER_STATUS] Loader %s announcement: sent=%s failed=%s", status_label, sent, failed)


# ==========================================
# Group Category Routing System Commands (v1.2)
# ==========================================

async def category_a_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /A command executed inside any Client Group by Super Admin.
    Assigns the group to Category A (Trusted Groups).
    """
    if not await verify_admin_and_group(update, context):
        return

    chat = update.effective_chat
    group_name = chat.title or "Client Group"

    await set_client_group_category(chat.id, group_name, "A")
    logger.info(f"[CATEGORY] Group assigned to Category A. Chat ID: {chat.id}")

    await update.effective_message.reply_text("✅ This group has been assigned to Category A.")


async def category_b_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /B command executed inside any Client Group by Super Admin.
    Assigns the group to Category B (Payment Required Groups).
    """
    if not await verify_admin_and_group(update, context):
        return

    chat = update.effective_chat
    group_name = chat.title or "Client Group"

    await set_client_group_category(chat.id, group_name, "B")
    logger.info(f"[CATEGORY] Group assigned to Category B. Chat ID: {chat.id}")

    await update.effective_message.reply_text("✅ This group has been assigned to Category B.")


async def category_check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /category command executed inside a Client Group to check category.
    """
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        if update.effective_message:
            await update.effective_message.reply_text("⚠️ This command must be executed inside a Telegram Group.")
        return

    group_name = chat.title or "Client Group"
    category = await get_client_group_category(chat.id)

    reply_msg = (
        f"Current Category\n\n"
        f"Group:\n{group_name}\n\n"
        f"Category:\n{category}"
    )
    await update.effective_message.reply_text(reply_msg)


async def remove_category_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /removecategory command executed inside a Client Group by Super Admin.
    """
    if not await verify_admin_and_group(update, context):
        return

    chat = update.effective_chat
    await remove_client_group_category(chat.id)

    await update.effective_message.reply_text("✅ Group category removed successfully.")


async def paymentgroup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /paymentgroup command executed inside the private Payment Review Group by Super Admin.
    """
    if not await verify_admin_and_group(update, context):
        return

    chat = update.effective_chat
    group_name = chat.title or "Payment Review Group"

    await update_payment_review_group(chat.id, group_name)
    await update.effective_message.reply_text("✅ Payment Review Group configured successfully.")


async def approve_order_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /approve <order_id> command executed inside Payment Review Group (-1004441603990) or by Super Admin.
    Updates order status to Approved, forwards original order to Loader Group.
    """
    chat = update.effective_chat
    user = update.effective_user

    payment_review_id = BOT_SETTINGS["payment_review_group_id"] or Config.PAYMENT_REVIEW_GROUP_ID
    is_in_payment_group = bool(chat and chat.id == payment_review_id)
    is_admin_user = is_super_admin(user.id if user else None)

    if not is_in_payment_group and not is_admin_user:
        if update.effective_message:
            await update.effective_message.reply_text("⛔ This command can only be used inside the Payment Review Group.")
        return

    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.effective_message.reply_text("⚠️ Usage: <code>/approve 1025</code>", parse_mode="HTML")
        return

    order_id = int(context.args[0].lstrip("#"))
    order = await get_order_by_id(order_id)

    if not order:
        await update.effective_message.reply_text(f"❌ Order #{order_id} not found.")
        return

    # Update order status to Approved
    await update_order_status(order.id, "Approved")

    loader_group_id = BOT_SETTINGS["delivery_group_id"]
    if loader_group_id and order.client_chat_id and order.original_message_id:
        try:
            try:
                forwarded_msg = await context.bot.copy_message(
                    chat_id=loader_group_id,
                    from_chat_id=order.client_chat_id,
                    message_id=order.original_message_id
                )
            except Exception as e_copy:
                logger.exception(f"copy_message failed: {e_copy}")
                forwarded_msg = await context.bot.send_message(
                    chat_id=loader_group_id,
                    text=f"Order #{order.id} | Email: {order.email}"
                )

            await set_order_loader_message_id(order.id, forwarded_msg.message_id, loader_group_id=loader_group_id)
            logger.info(f"[PAYMENT] Order #{order.id} approved. Forwarded to Loader Group.")
        except Exception as e:
            logger.exception(f"[PAYMENT] Failed to forward approved Order #{order.id} to Loader Group: {e}")
    else:
        logger.warning(f"[PAYMENT] Order #{order.id} approved, but Loader Group is not configured yet!")

    await update.effective_message.reply_text(f"✅ Order #{order.id} approved and forwarded to Loader Group.")


async def reject_order_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /reject <order_id> command executed inside Payment Review Group (-1004441603990) or by Super Admin.
    Updates order status to Rejected. Does NOT forward to Loader Group.
    """
    chat = update.effective_chat
    user = update.effective_user

    payment_review_id = BOT_SETTINGS["payment_review_group_id"] or Config.PAYMENT_REVIEW_GROUP_ID
    is_in_payment_group = bool(chat and chat.id == payment_review_id)
    is_admin_user = is_super_admin(user.id if user else None)

    if not is_in_payment_group and not is_admin_user:
        if update.effective_message:
            await update.effective_message.reply_text("⛔ This command can only be used inside the Payment Review Group.")
        return

    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.effective_message.reply_text("⚠️ Usage: <code>/reject 1025</code>", parse_mode="HTML")
        return

    order_id = int(context.args[0].lstrip("#"))
    order = await get_order_by_id(order_id)

    if not order:
        await update.effective_message.reply_text(f"❌ Order #{order_id} not found.")
        return

    # Update order status to Rejected
    await update_order_status(order.id, "Rejected")
    logger.info(f"[PAYMENT] Order #{order.id} rejected.")

    await update.effective_message.reply_text(f"❌ Order #{order.id} rejected.")


# ==========================================
# Role-Based User Management Commands
# ==========================================

async def user_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles /user delivery add <user_id> and /user delivery remove <user_id> commands (Super Admin only).
    """
    if not await check_admin_permission(update):
        return

    args = context.args or []

    if len(args) == 3 and args[0].lower() == "delivery":
        sub_action = args[1].lower()
        target_uid_str = args[2].strip()

        if not target_uid_str.isdigit():
            await update.effective_message.reply_text("❌ Invalid Telegram User ID. Must be numeric.", parse_mode="HTML")
            return

        target_uid = int(target_uid_str)

        if sub_action == "add":
            success, msg = await add_authorized_user(target_uid, role="delivery")
            reply = (
                f"✅ Delivery user added successfully.\n\n"
                f"User ID:\n{target_uid}"
            )
            await update.effective_message.reply_text(reply)
            return

        elif sub_action == "remove":
            success, msg = await remove_authorized_user(target_uid)
            if success:
                reply = (
                    f"✅ Delivery user removed successfully.\n\n"
                    f"User ID:\n{target_uid}"
                )
            else:
                reply = f"❌ {msg}"
            await update.effective_message.reply_text(reply)
            return

    usage_msg = (
        "🛠 <b>User Management Usage</b>\n\n"
        "• <code>/user delivery add 123456789</code>\n"
        "• <code>/user delivery remove 123456789</code>\n"
        "• <code>/users</code> - List all authorized users"
    )
    await update.effective_message.reply_text(usage_msg, parse_mode="HTML")


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles /users command listing Super Admin and Delivery Users (Super Admin only).
    """
    if not await check_admin_permission(update):
        return

    user_groups = await get_all_authorized_users()
    admins = user_groups.get("admin", [1573531032])
    delivery_users = user_groups.get("delivery", [])

    lines = ["👑 Super Admin\n"]
    for a in admins:
        lines.append(f"{a}")

    lines.append("\n📦 Delivery Users\n")
    if delivery_users:
        for d in delivery_users:
            lines.append(f"{d}")
    else:
        lines.append("None")

    await update.effective_message.reply_text("\n".join(lines))


# ==========================================
# Self-Configuring Commands & Validation
# ==========================================

async def verify_admin_and_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Validates Admin user permission, group chat type, and Bot Admin status."""
    chat = update.effective_chat
    user = update.effective_user

    if not is_super_admin(user.id if user else None):
        if update.effective_message:
            await update.effective_message.reply_text("⛔ You are not authorized to use this command.")
        return False

    if not chat or chat.type not in ("group", "supergroup"):
        if update.effective_message:
            await update.effective_message.reply_text("⚠️ This command must be executed inside a Telegram Group or Supergroup.")
        return False

    try:
        bot_member = await chat.get_member(context.bot.id)
        if bot_member.status not in ("administrator", "creator"):
            if update.effective_message:
                await update.effective_message.reply_text("❌ Please promote the bot to an Administrator in this group first.")
            return False
    except Exception as e:
        logger.warning(f"Error checking bot admin permissions: {e}")
        if update.effective_message:
            await update.effective_message.reply_text("❌ Failed to verify bot admin permissions in this chat.")
        return False

    return True


async def source_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /source command run inside Group 1 (Client Group).
    Saves Chat ID and Name to DB as Client Group and immediately updates BOT_SETTINGS cache.
    """
    if not await verify_admin_and_group(update, context):
        return

    chat = update.effective_chat
    group_name = chat.title or "Client Group"

    logger.info(f"[SOURCE] Command received in chat: {chat.id}")
    logger.info("[SOURCE] Saving Source Group...")
    settings = await update_source_group(chat.id, group_name)

    title_escaped = html.escape(settings.source_group_title or group_name)

    reply_msg = (
        f"✅ <b>Client Group Saved</b>\n\n"
        f"<b>Group:</b>\n{title_escaped}\n\n"
        f"<b>ID:</b>\n<code>{settings.source_group_id}</code>"
    )
    await update.effective_message.reply_text(reply_msg, parse_mode="HTML")


async def delivery_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /delivery command run inside Group 2 (Loader Group).
    Saves Chat ID and Name to DB as Loader Group and immediately updates BOT_SETTINGS cache.
    """
    if not await verify_admin_and_group(update, context):
        return

    chat = update.effective_chat
    group_name = chat.title or "Loader Group"

    logger.info(f"[DELIVERY_GROUP] Command received in chat: {chat.id}")
    logger.info("[DELIVERY_GROUP] Saving Delivery Group...")
    settings = await update_delivery_group(chat.id, group_name)

    title_escaped = html.escape(settings.delivery_group_title or group_name)

    reply_msg = (
        f"✅ <b>Loader Group Saved</b>\n\n"
        f"<b>Group:</b>\n{title_escaped}\n\n"
        f"<b>ID:</b>\n<code>{settings.delivery_group_id}</code>"
    )
    await update.effective_message.reply_text(reply_msg, parse_mode="HTML")


async def groups_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /groups command displaying active group settings from database."""
    if not await check_admin_permission(update):
        return

    settings = await get_current_settings()

    src_title = html.escape(settings.source_group_title or "Unconfigured")
    del_title = html.escape(settings.delivery_group_title or "Unconfigured")

    msg = (
        f"📥 <b>Client Group</b>\n\n{src_title}\n\n"
        f"📤 <b>Loader Group</b>\n\n{del_title}\n\n"
        f"<b>Status</b>\n\nReady"
    )
    await update.effective_message.reply_text(msg, parse_mode="HTML")


async def resetgroups_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /resetgroups command."""
    if not await check_admin_permission(update):
        return

    await reset_groups()
    await update.effective_message.reply_text("✅ All group settings have been reset.", parse_mode="HTML")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /status command displaying system diagnostics."""
    if not await check_admin_permission(update):
        return

    settings = await get_current_settings()
    stats = await get_detailed_stats()

    src_str = html.escape(settings.source_group_title or "Unconfigured")
    if settings.source_group_id:
        src_str += f" ({settings.source_group_id})"

    del_str = html.escape(settings.delivery_group_title or "Unconfigured")
    if settings.delivery_group_id:
        del_str += f" ({settings.delivery_group_id})"

    active_status_str = "🟢 ACTIVE" if BOT_SETTINGS.get("is_active", True) else "🔴 PAUSED (OFF)"

    msg = (
        "🤖 <b>Bot Status</b>\n\n"
        f"<b>Status:</b> Online ({active_status_str})\n"
        f"<b>Database:</b> Connected ({get_db_type_name()})\n"
        f"<b>Client Group:</b> {src_str}\n"
        f"<b>Loader Group:</b> {del_str}\n"
        f"<b>Total Orders:</b> {stats['total_orders']}\n"
        f"<b>Pending Orders:</b> {stats['pending_orders']}\n"
        f"<b>Delivered Orders:</b> {stats['delivered_orders']}\n"
        f"<b>Version:</b> v1.0.0\n"
        f"<b>Uptime:</b> {get_uptime_str()}"
    )
    await update.effective_message.reply_text(msg, parse_mode="HTML")


async def turn_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /on or /turnon command to enable order detection."""
    if not await check_admin_permission(update):
        return

    await set_bot_active_status(True)
    await update.effective_message.reply_text(
        "🟢 <b>Bot is now TURNED ON</b>\n\nOrder detection and message processing are active.",
        parse_mode="HTML"
    )


async def turn_off_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /off or /turnoff command to disable order detection."""
    if not await check_admin_permission(update):
        return

    await set_bot_active_status(False)
    await update.effective_message.reply_text(
        "🔴 <b>Bot is now TURNED OFF</b>\n\nOrder detection and message processing are paused.",
        parse_mode="HTML"
    )


async def setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /setup command showing step-by-step guidance."""
    if not await check_admin_permission(update):
        return

    settings = await get_current_settings()
    src_ok = bool(settings.source_group_id)
    del_ok = bool(settings.delivery_group_id)

    lines = [
        "🤖 <b>Two-Group Reply-Based Setup Wizard</b>\n",
        f"{'✅' if src_ok else '❌'} <b>Client Group:</b> {html.escape(settings.source_group_title or 'Unconfigured')}",
        f"{'✅' if del_ok else '❌'} <b>Loader Group:</b> {html.escape(settings.delivery_group_title or 'Unconfigured')}\n",
        "<b>Setup Instructions:</b>",
        "1. Add bot to Client Group → Promote to Admin → Send <code>/source</code>",
        "2. Add bot to Loader Group → Promote to Admin → Send <code>/delivery</code>"
    ]
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


# ==========================================
# Order Management Commands
# ==========================================

async def pending_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show only this Client Group's Category A orders still awaiting delivery."""
    if not await check_admin_permission(update):
        return

    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return

    is_client_group = (
        chat.id == BOT_SETTINGS.get("source_group_id")
        or chat.id in CLIENT_GROUPS_CACHE
    )
    category = CLIENT_GROUPS_CACHE.get(chat.id, "A")
    if not is_client_group or category != "A":
        await message.reply_text("⚠️ /pending sirf Category A Client Group mein available hai.")
        return

    all_pending = await get_pending_orders()
    pending = [
        order for order in all_pending
        if order.client_chat_id == chat.id
        and order.category == "A"
        and order.status == "Pending"
        and order.loader_group_id
        and order.loader_message_id
    ]

    if not pending:
        await message.reply_text("✅ Is group mein koi pending order nahi. All orders delivered!")
        return

    await message.reply_text(f"⏳ <b>Pending Orders: {len(pending)}</b>", parse_mode="HTML")
    for idx, order in enumerate(pending, 1):
        created_str = order.created_at.strftime("%Y-%m-%d %H:%M UTC") if order.created_at else "N/A"
        email_escaped = html.escape(order.email or "N/A")
        pkg_escaped = html.escape(order.package or "Standard Package")
        text = (
            f"<b>#{idx} Pending</b>\n"
            f"Order: <code>#{order.id}</code>\n"
            f"Email: <code>{email_escaped}</code>\n"
            f"Package: <i>{pkg_escaped}</i>\n"
            f"Since: <code>{created_str}</code>"
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔔 Reminder", callback_data=f"pending_remind:{order.id}")
        ]])
        await message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


async def pending_reminder_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a reminder to the exact loader group for one pending order."""
    query = update.callback_query
    if not query:
        return
    if not is_super_admin(query.from_user.id):
        await query.answer("⛔ Only Super Admin can send pending reminders.", show_alert=True)
        return

    try:
        order_id = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer("Invalid order reference.", show_alert=True)
        return

    order = await get_order_by_id(order_id)
    if not order:
        await query.answer("Order not found.", show_alert=True)
        return
    if query.message.chat_id != order.client_chat_id:
        await query.answer("This reminder belongs to another Client Group.", show_alert=True)
        return
    if order.category != "A" or order.status != "Pending":
        await query.answer("This order is no longer pending.", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if not order.loader_group_id or not order.loader_message_id:
        await query.answer("Loader order message is not linked.", show_alert=True)
        return

    try:
        await context.bot.send_message(
            chat_id=order.loader_group_id,
            text=(
                f"⏰ <b>Pending Order Reminder</b>\n"
                f"Order: <code>#{order.id}</code>\n"
                f"Email: <code>{html.escape(order.email or 'N/A')}</code>"
            ),
            parse_mode="HTML",
            reply_to_message_id=order.loader_message_id
        )
    except TelegramError:
        logger.exception("[PENDING] Failed to send loader reminder for Order #%s.", order.id)
        await query.answer("Reminder could not be sent to loader group.", show_alert=True)
        return

    await query.answer("Reminder sent to loader group.")
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        logger.debug("[PENDING] Could not remove reminder button for Order #%s.", order.id)



async def delivered_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /delivered command showing latest delivered orders."""
    if not await check_admin_permission(update):
        return

    delivered = await get_delivered_orders(limit=15)
    if not delivered:
        await update.effective_message.reply_text("ℹ️ No delivered orders found.")
        return

    details = [f"✅ <b>Latest Delivered Orders ({len(delivered)})</b>:\n"]
    for idx, order in enumerate(delivered, 1):
        delivered_str = order.delivered_at.strftime("%Y-%m-%d %H:%M UTC") if order.delivered_at else "N/A"
        email_escaped = html.escape(order.email)
        price_str = f" | Price: Rs.{order.price}" if order.price else ""
        details.append(f"{idx}. Order <code>#{order.id}</code> | Email: <code>{email_escaped}</code>{price_str} | Images: <code>{len(order.images)}</code> | Delivered: <code>{delivered_str}</code>")

    await update.effective_message.reply_text("\n".join(details), parse_mode="HTML")


async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /find <order_id_or_email> command."""
    if not await check_admin_permission(update):
        return

    if not context.args:
        await update.effective_message.reply_text("⚠️ Usage: <code>/find 10025</code> or <code>/find email@example.com</code>", parse_mode="HTML")
        return

    raw_arg = context.args[0].strip()

    if raw_arg.lstrip("#").isdigit():
        order_id = int(raw_arg.lstrip("#"))
        order = await get_order_by_id(order_id)
        if not order:
            await update.effective_message.reply_text(f"❌ Order <code>#{order_id}</code> not found.", parse_mode="HTML")
            return
        orders = [order]
    else:
        email = extract_email(raw_arg)
        if not email:
            await update.effective_message.reply_text("❌ Invalid Order ID or email format.")
            return
        orders = await get_all_orders_by_email(email)

    if not orders:
        await update.effective_message.reply_text("❌ No matching orders found.")
        return

    details = [f"🔍 <b>Found {len(orders)} matching order(s)</b>:\n"]
    for idx, order in enumerate(orders, 1):
        created_str = order.created_at.strftime("%Y-%m-%d %H:%M UTC")
        delivered_str = order.delivered_at.strftime("%Y-%m-%d %H:%M UTC") if order.delivered_at else "N/A"
        email_escaped = html.escape(order.email)
        price_str = f" | Price: Rs.{order.price}" if order.price else ""
        status_icon = "✅" if order.status == "Delivered" else ("⏳" if order.status in ("Pending", "Pending Approval", "Pending Payment") else "❌")
        details.append(
            f"{idx}. {status_icon} Order <code>#{order.id}</code> | Status: <b>{order.status}</b>\n"
            f"    Email: <code>{email_escaped}</code>{price_str} | Images: <b>{len(order.images)}</b>\n"
            f"    Created: <code>{created_str}</code> | Delivered: <code>{delivered_str}</code>"
        )

    await update.effective_message.reply_text("\n".join(details), parse_mode="HTML")


async def order_info_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /order <order_id> command displaying complete order information."""
    if not await check_admin_permission(update):
        return

    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.effective_message.reply_text("⚠️ Usage: <code>/order 10025</code>", parse_mode="HTML")
        return

    order_id = int(context.args[0].lstrip("#"))
    order = await get_order_by_id(order_id)

    if not order:
        await update.effective_message.reply_text(f"❌ Order <code>#{order_id}</code> not found.", parse_mode="HTML")
        return

    created_str = order.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    delivered_str = order.delivered_at.strftime("%Y-%m-%d %H:%M:%S UTC") if order.delivered_at else "Pending"
    email_escaped = html.escape(order.email)
    pkg_escaped = html.escape(order.package or "Standard Package")

    status_icon = "✅" if order.status == "Delivered" else ("⏳" if order.status in ("Pending", "Pending Approval", "Pending Payment") else "❌")

    msg = (
        f"📦 <b>Order Detailed Information</b>\n\n"
        f"<b>Order ID:</b> #{order.id}\n"
        f"<b>Status:</b> {status_icon} {order.status}\n"
        f"<b>Category:</b> {order.category or 'A'}\n"
        f"<b>Price:</b> {order.price or 'Unset'}\n"
        f"<b>Email:</b> <code>{email_escaped}</code>\n"
        f"<b>Package:</b> <i>{pkg_escaped}</i>\n"
        f"<b>Stored Images:</b> {len(order.images)}\n"
        f"<b>Client Chat ID:</b> <code>{order.client_chat_id or 'N/A'}</code>\n"
        f"<b>Loader Group ID:</b> <code>{order.loader_group_id or 'N/A'}</code>\n"
        f"<b>Loader Msg ID:</b> <code>{order.loader_message_id or 'N/A'}</code>\n"
        f"<b>Created Time:</b> <code>{created_str}</code>\n"
        f"<b>Delivered Time:</b> <code>{delivered_str}</code>"
    )
    await update.effective_message.reply_text(msg, parse_mode="HTML")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /cancel <order_id> command."""
    if not await check_admin_permission(update):
        return

    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.effective_message.reply_text("⚠️ Usage: <code>/cancel 10025</code>", parse_mode="HTML")
        return

    order_id = int(context.args[0].lstrip("#"))
    order, success = await cancel_order(order_id)

    if not success or not order:
        await update.effective_message.reply_text(f"❌ Order <code>#{order_id}</code> not found.", parse_mode="HTML")
        return

    await update.effective_message.reply_text(f"✅ Order <code>#{order_id}</code> has been cancelled successfully.", parse_mode="HTML")


async def resend_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /resend <order_id_or_email> command."""
    if not await check_admin_permission(update):
        return

    if not context.args:
        await update.effective_message.reply_text("⚠️ Usage: <code>/resend 10025</code> or <code>/resend email@example.com</code>", parse_mode="HTML")
        return

    raw_arg = context.args[0].strip()

    if raw_arg.lstrip("#").isdigit():
        order_id = int(raw_arg.lstrip("#"))
        await update.effective_message.reply_text(f"⏳ Processing re-delivery for Order <code>#{order_id}</code>...", parse_mode="HTML")
        res = await deliver_order_by_id(
            bot=context.bot,
            order_id=order_id,
            target_delivery_chat_id=update.effective_chat.id
        )
        if res:
            await update.effective_message.reply_text(f"✅ Re-delivery of Order <code>#{order_id}</code> completed.", parse_mode="HTML")
        else:
            await update.effective_message.reply_text(f"❌ Re-delivery of Order <code>#{order_id}</code> failed.", parse_mode="HTML")
    else:
        email = extract_email(raw_arg)
        if not email:
            await update.effective_message.reply_text("❌ Invalid Order ID or email format.")
            return

        await update.effective_message.reply_text(f"⏳ Processing re-delivery for <code>{html.escape(email)}</code>...", parse_mode="HTML")
        await deliver_images_for_email(
            bot=context.bot,
            chat_id=update.effective_chat.id,
            email=email,
            reply_to_message_id=update.effective_message.message_id
        )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /stats command displaying detailed dashboard statistics."""
    if not await check_admin_permission(update):
        return

    stats = await get_detailed_stats()

    msg = (
        "📊 <b>Bot Statistics Dashboard</b>\n\n"
        f"📦 <b>Total Orders:</b> <code>{stats['total_orders']}</code>\n"
        f"⏳ <b>Pending Orders:</b> <code>{stats['pending_orders']}</code>\n"
        f"✅ <b>Delivered Orders:</b> <code>{stats['delivered_orders']}</code>\n"
        f"❌ <b>Cancelled Orders:</b> <code>{stats['cancelled_orders']}</code>\n\n"
        f"📅 <b>Today's Orders:</b> <code>{stats['today_orders']}</code>\n"
        f"🚀 <b>Today's Deliveries:</b> <code>{stats['today_deliveries']}</code>\n"
        f"⚡ <b>Avg Delivery Time:</b> <code>{stats['avg_delivery_time']}</code>\n\n"
        f"⚙️ <b>Retention Limit:</b> <code>{Config.CLEANUP_DAYS} Days</code>"
    )
    await update.effective_message.reply_text(msg, parse_mode="HTML")


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /delete command to purge records for an email."""
    if not await check_admin_permission(update):
        return

    if not context.args:
        await update.effective_message.reply_text("⚠️ Usage: <code>/delete email@example.com</code>", parse_mode="HTML")
        return

    raw_input = " ".join(context.args)
    email = extract_email(raw_input)

    if not email:
        await update.effective_message.reply_text("❌ Invalid email format provided.")
        return

    deleted_count = await delete_orders_by_email(email)
    email_escaped = html.escape(email)
    if deleted_count > 0:
        await update.effective_message.reply_text(f"✅ Successfully deleted <b>{deleted_count}</b> record(s) for <code>{email_escaped}</code>.", parse_mode="HTML")
    else:
        await update.effective_message.reply_text(f"❌ No records found for <code>{email_escaped}</code>.", parse_mode="HTML")


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /export command generating and sending a CSV export."""
    if not await check_admin_permission(update):
        return

    await update.effective_message.reply_text("⏳ Generating database CSV export...")

    csv_data = await export_orders_to_csv()
    csv_bytes = csv_data.encode("utf-8")
    document_file = io.BytesIO(csv_bytes)
    document_file.name = "orders_export.csv"

    await update.effective_message.reply_document(
        document=document_file,
        caption="📄 <b>Orders Database Export (CSV)</b>",
        parse_mode="HTML"
    )


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /backup command creating and sending a SQLite database file backup."""
    if not await check_admin_permission(update):
        return

    db_path = await get_db_file_path()
    if not db_path:
        await update.effective_message.reply_text("⚠️ Backup available only for local SQLite database installations.")
        return

    await update.effective_message.reply_text("⏳ Creating SQLite database backup...")
    try:
        with open(db_path, "rb") as f:
            db_bytes = f.read()

        db_file = io.BytesIO(db_bytes)
        db_file.name = "bot_database_backup.db"

        await update.effective_message.reply_document(
            document=db_file,
            caption="💾 <b>SQLite Database Backup</b>",
            parse_mode="HTML"
        )
    except Exception as e:
        logger.exception(f"Error creating database backup: {e}")
        await update.effective_message.reply_text(f"❌ Failed to create database backup: {e}")


async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /restore command to restore SQLite database from an attached .db file."""
    if not await check_admin_permission(update):
        return

    message = update.effective_message
    if not message.reply_to_message or not message.reply_to_message.document:
        await update.effective_message.reply_text(
            "⚠️ Usage: Reply to a message containing an attached <code>.db</code> backup file with <code>/restore</code>.",
            parse_mode="HTML"
        )
        return

    doc = message.reply_to_message.document
    if not doc.file_name.endswith(".db"):
        await update.effective_message.reply_text("❌ Attached file must be a <code>.db</code> database backup file.", parse_mode="HTML")
        return

    db_path = await get_db_file_path()
    if not db_path:
        await update.effective_message.reply_text("⚠️ Restore is supported only for SQLite database installations.")
        return

    await update.effective_message.reply_text("⏳ Restoring database from backup file...")
    try:
        telegram_file = await context.bot.get_file(doc.file_id)
        backup_dest = f"{db_path}.bak"

        await dispose_engine()

        if os.path.exists(db_path):
            shutil.copyfile(db_path, backup_dest)

        await telegram_file.download_to_drive(custom_path=db_path)
        await init_db()

        await update.effective_message.reply_text("✅ Database successfully restored from backup!")
    except Exception as e:
        logger.exception(f"Error restoring database backup: {e}")
        await update.effective_message.reply_text(f"❌ Database restore failed: {e}")


async def getprice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display saved Category A CP prices, bonus offers, and delivery timings."""
    normal_prices, _ = await get_category_a_prices()
    extra = await get_category_a_announcement_settings()
    lines = ["💰 <b>Current Category A Price List</b>", "", "<b>Normal CP Prices</b>"]
    for package in sorted(normal_prices, reverse=True):
        lines.append(f"{package:,} CP → {html.escape(normal_prices[package])}")
    speed_prices = extra["delivery_info"].get("_speed_prices", {})
    if speed_prices:
        lines.extend(["", "<b>Speed-wise CP Prices</b>"])
        for speed in ("Fast", "Normal", "Slow"):
            prices = speed_prices.get(speed, {})
            if prices:
                lines.append(f"<b>{speed}</b>")
                for cp, price in sorted(prices.items(), key=lambda item: int(item[0]), reverse=True):
                    lines.append(f"{int(cp):,} CP → {html.escape(str(price))}")
        lines.append("Default speed: Fast")
    if extra["delivery_info"].get("Account Type"):
        lines.append("Account Type: " + html.escape(str(extra["delivery_info"]["Account Type"])))
    lines.extend(["", "<b>Bonus Account Offers</b>"])
    for offer in extra["bonus_offers"]:
        price = html.escape(str(offer.get("price") or "Price not specified"))
        lines.append(f'{offer.get("account_cp")} CP Account → {price}')
        for detail in offer.get("details", []):
            lines.append(f"  • {html.escape(str(detail))}")
    if extra["delivery_info"].get("Password Instruction"):
        lines.append("🔐 " + html.escape(str(extra["delivery_info"]["Password Instruction"])))
    lines.extend(["", "<b>Delivery Information</b>"])
    for speed, detail in extra["delivery_info"].items():
        lines.append(f"{html.escape(str(speed))}: {html.escape(str(detail))}")
    lines.append("\nDouble CP: Disabled")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def updateprice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start Smart Price Reader announcement intake for an admin."""
    if not await check_admin_permission(update):
        return
    user = update.effective_user
    if not user:
        return
    prompt = await update.effective_message.reply_text(
        "💰 <b>Smart Price Reader</b>\n\n"
        "Apna complete price announcement is message ka reply karke paste karein.\n"
        "Bot Normal CP Prices, 10/20/30 CP Bonus Account Offers aur Fast/Normal/Slow Delivery Information extract karega.\n\n"
        "Save karne se pehle preview aur confirmation milegi.\n"
        "Double CP filhal disabled rahega.\n"
        "⚠️ Koi missing price ya timing assume nahi ki jayegi.",
        parse_mode="HTML"
    )
    CATEGORY_A_PRICE_UPDATE_SESSION[user.id] = {"prompt_message_id": prompt.message_id}


async def category_a_price_update_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Parse a complete announcement and show a confirmation preview; never save on intake."""
    message, user = update.effective_message, update.effective_user
    if not message or not user or user.id not in CATEGORY_A_PRICE_UPDATE_SESSION:
        return
    if not is_admin(user.id):
        CATEGORY_A_PRICE_UPDATE_SESSION.pop(user.id, None)
        return
    session = CATEGORY_A_PRICE_UPDATE_SESSION[user.id]
    if not message.reply_to_message or message.reply_to_message.message_id != session["prompt_message_id"]:
        return

    draft = parse_price_announcement(message.text or "")
    if not (draft["normal_prices"] or draft.get("speed_prices") or draft["bonus_offers"] or draft["delivery_info"]):
        await message.reply_text("❌ Koi supported price, offer ya delivery detail extract nahi hui. /updateprice dobara use karein.")
        CATEGORY_A_PRICE_UPDATE_SESSION.pop(user.id, None)
        return

    CATEGORY_A_PRICE_UPDATE_SESSION[user.id] = {"draft": draft}
    lines = ["🔎 <b>SMART PRICE READER — REVIEW</b>", ""]
    if draft.get("account_type"):
        lines.append("Account Type: " + html.escape(draft["account_type"]))
    lines.append("<b>Normal CP Prices</b>")
    if draft["normal_prices"]:
        for cp, price in sorted(draft["normal_prices"].items(), reverse=True):
            lines.append(f"{cp:,} CP → {html.escape(price)}")
    else:
        lines.append("No new Normal CP prices found — existing catalog will remain unchanged.")
    lines.extend(["", "<b>Speed-wise CP Prices</b>"])
    if draft.get("speed_prices"):
        for speed in ("Fast", "Normal", "Slow"):
            prices = draft["speed_prices"].get(speed, {})
            if prices:
                lines.append(f"<b>{speed}</b>")
                for cp, price in sorted(prices.items(), reverse=True):
                    lines.append(f"{cp:,} CP → {html.escape(price)}")
        lines.append("Default speed: Fast")
    else:
        lines.append("No speed-specific prices found.")
    lines.extend(["", "<b>Bonus Account Offers</b>"])
    if draft["bonus_offers"]:
        for offer in draft["bonus_offers"]:
            price = html.escape(offer["price"] or "Not specified")
            lines.append(f'{offer["account_cp"]} CP Account → {price}')
            for detail in offer["details"]:
                lines.append(f"  • {html.escape(detail)}")
    else:
        lines.append("No bonus offers found — existing offers will remain unchanged.")
    lines.extend(["", "<b>Delivery Information</b>"])
    if draft["delivery_info"]:
        for speed, detail in draft["delivery_info"].items():
            lines.append(f"{html.escape(speed)}: {html.escape(detail)}")
    else:
        lines.append("No delivery timings found — existing timings will remain unchanged.")
    if draft.get("password_instruction"):
        lines.extend(["", "🔐 " + html.escape(draft["password_instruction"])])
    if draft["warnings"]:
        lines.extend(["", "<b>Review Notes</b>"])
        lines.extend(f"• {html.escape(warning)}" for warning in draft["warnings"])
    lines.extend(["", "⚠️ Double CP is disabled. Nothing has been saved yet."])
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Confirm & Save", callback_data="smartprice_confirm"),
        InlineKeyboardButton("❌ Cancel", callback_data="smartprice_cancel")
    ]])
    await message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=keyboard)


async def smart_price_review_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Persist the reviewed draft only after an authorized admin confirms."""
    query = update.callback_query
    if not query:
        return
    user = query.from_user
    if not user or not is_admin(user.id):
        await query.answer("Not authorized.", show_alert=True)
        return
    session = CATEGORY_A_PRICE_UPDATE_SESSION.get(user.id)
    if not session or "draft" not in session:
        await query.answer("Preview expired. Run /updateprice again.", show_alert=True)
        return
    if query.data == "smartprice_cancel":
        CATEGORY_A_PRICE_UPDATE_SESSION.pop(user.id, None)
        await query.answer("Cancelled.")
        await query.edit_message_text("❌ Price announcement cancelled. No changes saved.")
        return
    if query.data != "smartprice_confirm":
        await query.answer()
        return

    draft = session["draft"]
    if draft["normal_prices"]:
        _, current_double = await get_category_a_prices()
        await replace_category_a_prices(draft["normal_prices"], current_double)
    if draft["bonus_offers"] or draft["delivery_info"] or draft.get("speed_prices"):
        current = await get_category_a_announcement_settings()
        offers = draft["bonus_offers"] if draft["bonus_offers"] else current["bonus_offers"]
        delivery = dict(current["delivery_info"])
        delivery.update(draft["delivery_info"])
        if draft.get("speed_prices"):
            delivery["_speed_prices"] = {
                speed: {str(cp): price for cp, price in prices.items()}
                for speed, prices in draft["speed_prices"].items()
            }
        if draft.get("account_type"):
            delivery["Account Type"] = draft["account_type"]
        if draft.get("password_instruction"):
            delivery["Password Instruction"] = draft["password_instruction"]
        await replace_category_a_announcement_settings(offers, delivery)

    CATEGORY_A_PRICE_UPDATE_SESSION.pop(user.id, None)
    await query.answer("Saved successfully.")
    await query.edit_message_text(
        "✅ <b>Price announcement saved successfully.</b>\n"
        f"Normal CP prices: {len(draft['normal_prices'])} extracted\n"
        f"Speed-wise CP prices: {sum(len(v) for v in draft.get('speed_prices', {}).values())} extracted\n"
        f"Bonus offers: {len(draft['bonus_offers'])} extracted\n"
        f"Delivery entries: {len(draft['delivery_info'])} extracted\n"
        "Double CP: Disabled\nCategory B: Unchanged.",
        parse_mode="HTML"
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the /start command."""
    if not await check_admin_permission(update):
        return

    user = update.effective_user
    name = html.escape(user.first_name if user else "Admin")
    settings = await get_current_settings()

    welcome_msg = (
        f"🤖 <b>Telegram Email Image Delivery Bot v1.0.0</b>\n\n"
        f"Welcome {name}! You are authenticated as a bot administrator.\n\n"
        f"📥 <b>Client Group</b>: {html.escape(settings.source_group_title or 'Unconfigured')}\n"
        f"📤 <b>Loader Group</b>: {html.escape(settings.delivery_group_title or 'Unconfigured')}\n\n"
        f"Type <code>/help</code> or <code>/setup</code> for guidance."
    )
    await update.effective_message.reply_text(welcome_msg, parse_mode="HTML")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the /help command listing all commands."""
    if not await check_admin_permission(update):
        return

    help_msg = (
        "🛠 <b>Admin Commands & Management Suite</b>\n\n"
        "<b>Group Configuration:</b>\n"
        "• <code>/source</code> - Mark current group as Client Group\n"
        "• <code>/delivery</code> - Mark current group as Loader Group\n"
        "• <code>/paymentgroup</code> - Mark current group as Payment Review Group\n"
        "• <code>/A</code> - Set Client Group to Category A (Trusted)\n"
        "• <code>/B</code> - Set Client Group to Category B (Payment Review)\n"
        "• <code>/category</code> - View current group category\n"
        "• <code>/removecategory</code> - Remove group category\n"
        "• <code>/groups</code> - Show group status\n"
        "• <code>/resetgroups</code> - Reset all group settings\n"
        "• <code>/status</code> - Display bot status\n"
        "• <code>/setup</code> - View setup guide\n\n"
        "<b>Multi Loader Management:</b>\n"
        "• <code>/loaderadd</code> - Add a new Loader Group\n"
        "• <code>/loaderlist</code> - List all registered Loaders\n"
        "• <code>/loaderremove &lt;id&gt;</code> - Delete a Loader\n\n"
        "<b>Payment Review Workflow:</b>\n"
        "• <code>/approve &lt;id&gt;</code> - Approve Category B order & forward to Loader\n"
        "• <code>/reject &lt;id&gt;</code> - Reject Category B order\n\n"
        "<b>User Management:</b>\n"
        "• <code>/user delivery add &lt;id&gt;</code> - Add Delivery User\n"
        "• <code>/user delivery remove &lt;id&gt;</code> - Remove Delivery User\n"
        "• <code>/users</code> - List all authorized users\n\n"
        "<b>Order & Data Management:</b>\n"
        "• <code>/pending</code> - List pending orders\n"
        "• <code>/delivered</code> - List latest delivered orders\n"
        "• <code>/find &lt;id_or_email&gt;</code> - Search orders\n"
        "• <code>/order &lt;id&gt;</code> - Complete order information\n"
        "• <code>/cancel &lt;id&gt;</code> - Cancel a pending order\n"
        "• <code>/resend &lt;id&gt;</code> - Re-deliver an order\n"
        "• <code>/delete &lt;email&gt;</code> - Delete records for email\n"
        "• <code>/stats</code> - Rich statistics dashboard\n"
        "• <code>/export</code> - Export CSV report\n"
        "• <code>/backup</code> - Backup SQLite database\n"
        "• <code>/restore</code> - Restore SQLite database\n"
    )
    await update.effective_message.reply_text(help_msg, parse_mode="HTML")


async def removesource_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /removesource command."""
    if not await check_admin_permission(update):
        return

    await remove_source_group()
    await update.effective_message.reply_text("✅ Client Group Removed Successfully.", parse_mode="HTML")


async def removedelivery_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /removedelivery command."""
    if not await check_admin_permission(update):
        return

    await remove_delivery_group()
    await update.effective_message.reply_text("✅ Loader Group Removed Successfully.", parse_mode="HTML")
