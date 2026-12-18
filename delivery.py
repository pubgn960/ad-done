"""
Delivery engine handling media group aggregation, auto-splitting (max 10 items),
dispatching image albums to the Client Group with Email as First Image Caption,
Telegram API retries, database status updates, Loader confirmations, Telegram reactions,
and Category A Only Price Workflow in Client Group (client_chat_id & original_message_id).
Includes structured logging tags ([DELIVERY], [REACTION], [PRICE]).
"""

import html
import asyncio
import logging
import re
from decimal import Decimal
from datetime import datetime, timezone
from typing import List, Union, Optional, Any
from telegram import Bot, InputMediaPhoto, InputMediaDocument, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.error import TelegramError, RetryAfter, TimedOut, NetworkError

from config import Config
from email_parser import extract_last_email, get_category_a_price, extract_double_cp_packages
from database import (
    BOT_SETTINGS,
    CLIENT_GROUPS_CACHE,
    get_order_by_id,
    get_all_orders_by_email,
    get_current_settings,
    mark_order_delivered,
    delete_orders_by_email,
    update_order_price,
    post_category_a_ledger,
    get_category_a_prices,
    get_delivery_batch,
    claim_delivery_batch,
    mark_delivery_batch_needs_review,
    complete_delivery_batch
)
from models import Order, Image
from utils import safe_set_message_reaction

logger = logging.getLogger(__name__)

MAX_MEDIA_PER_ALBUM = 10
MediaUnion = Union[InputMediaPhoto, InputMediaDocument]


def chunk_list(lst: List[Any], chunk_size: int = MAX_MEDIA_PER_ALBUM) -> List[List[Any]]:
    """Splits a list into sublists of maximum length chunk_size."""
    return [lst[i:i + chunk_size] for i in range(0, len(lst), chunk_size)]


async def send_media_group_with_retry(
    bot: Bot,
    chat_id: int,
    media: List[MediaUnion],
    reply_to_message_id: Optional[int] = None,
    max_retries: int = Config.MAX_RETRY,
    delay: float = Config.RETRY_DELAY
) -> Optional[List[Any]]:
    """Sends a media group and returns Telegram messages, retrying transient failures."""
    if not media:
        return []

    for attempt in range(1, max_retries + 1):
        try:
            return await bot.send_media_group(
                chat_id=chat_id,
                media=media,
                reply_to_message_id=reply_to_message_id if attempt == 1 else None
            )
        except RetryAfter as e:
            wait_time = e.retry_after + 1
            logger.warning(f"Telegram Rate Limit (RetryAfter). Waiting {wait_time}s (Attempt {attempt}/{max_retries})...")
            await asyncio.sleep(wait_time)
        except (TimedOut, NetworkError) as e:
            logger.warning(f"Network error during send_media_group: {e}. Retrying in {delay}s...")
            await asyncio.sleep(delay)
        except TelegramError as e:
            logger.error(f"Telegram API Error delivering album: {e}")
            break
        except Exception as e:
            logger.error(f"Unexpected error delivering media group: {e}")
            break

    return None


async def deliver_order_by_id(
    bot: Bot,
    order_id: int,
    loader_chat_id: Optional[int] = None,
    loader_reply_msg_id: Optional[int] = None,
    target_delivery_chat_id: Optional[int] = None,
    caption_text: Optional[str] = None
) -> bool:
    """
    Delivers stored image albums for an order to the Client Group, placing Email as the caption
    of the FIRST image in the album (no separate text message or summary card sent to customer),
    adds ❤️ reactions to original customer message and loader delivery message, and notifies Loader Group.
    Category A only: posts the order price and running Client Group ledger after delivery.
    Category B delivery and pricing behavior remains unchanged.
    """
    order = await get_order_by_id(order_id)

    if not order or not order.images:
        logger.warning(f"[DELIVERY] Delivery attempted for Order #{order_id} but no stored images were found.")
        if loader_chat_id and loader_reply_msg_id:
            try:
                await bot.send_message(
                    chat_id=loader_chat_id,
                    text=f"❌ Unable to deliver order #{order_id}: No stored images found.",
                    reply_to_message_id=loader_reply_msg_id
                )
            except Exception:
                pass
        return False

    # Duplicate delivery prevention
    if order.status == "Delivered":
        logger.info(f"[DELIVERY] Duplicate Delivery | Order #{order_id} is already delivered. Ignored.")
        if loader_chat_id and loader_reply_msg_id:
            try:
                await bot.send_message(
                    chat_id=loader_chat_id,
                    text=f"⚠️ This order (#{order_id}) has already been delivered.",
                    reply_to_message_id=loader_reply_msg_id
                )
            except Exception:
                pass
        return False

    if order.status == "Cancelled":
        logger.info(f"[DELIVERY] Cancelled Order | Delivery attempted for cancelled Order #{order_id}. Ignored.")
        if loader_chat_id and loader_reply_msg_id:
            try:
                await bot.send_message(
                    chat_id=loader_chat_id,
                    text=f"❌ Order #{order_id} is already cancelled. Cannot deliver.",
                    reply_to_message_id=loader_reply_msg_id
                )
            except Exception:
                pass
        return False

    # Determine Client Group Chat ID (from order, target parameter, or in-memory cache)
    client_chat_id = target_delivery_chat_id or order.client_chat_id or BOT_SETTINGS["source_group_id"]
    loader_group_id = loader_chat_id or order.loader_group_id or BOT_SETTINGS["delivery_group_id"]

    if not client_chat_id:
        logger.error(f"[DELIVERY] Delivery failed: Client Group ID not found for Order #{order_id}.")
        if loader_group_id and loader_reply_msg_id:
            try:
                await bot.send_message(
                    chat_id=loader_group_id,
                    text="❌ Client Group is not configured yet. Send <code>/source</code> in your Client Group.",
                    reply_to_message_id=loader_reply_msg_id,
                    parse_mode="HTML"
                )
            except Exception:
                pass
        return False

    all_images: List[Image] = list(order.images)
    total_images = len(all_images)

    # Determine Email for First Image Caption: extract last email from loader caption or fallback to DB order.email
    caption_email = extract_last_email(caption_text)
    email_for_caption = caption_email if caption_email else order.email

    logger.info(f"[DELIVERY] Delivering Order #{order_id} ({total_images} images, caption email: '{email_for_caption}') to Client Group {client_chat_id}")

    # Resolve Category A price before delivery so the image caption can include package and price.
    order_category = order.category or (CLIENT_GROUPS_CACHE.get(client_chat_id, "A") if client_chat_id else "A")
    matched_price = None
    if order_category == "A" and client_chat_id:
        normal_prices, double_prices = await get_category_a_prices()
        double_prices.setdefault("80+80", "$1")
        matched_price = order.price or get_category_a_price(
            order.package, normal_prices=normal_prices, double_prices=double_prices
        )

    package_label = (order.package or "Package").strip()
    package_label = package_label.replace("Double CP:", "").strip()
    package_label = package_label.split("(Total:")[0].strip()
    if package_label and "CP" not in package_label.upper():
        package_label += " CP"

    delivery_caption = email_for_caption
    if order_category == "A" and matched_price:
        display_price = str(matched_price).replace("$", "").strip()
        delivery_caption += (
            f"\n\n📦 Delivered Package"
            f"\n\n✅ {package_label}"
            f"\n\n💰 Price: {display_price}$"
        )

    # 1. Dispatch image albums to Client Group in batches of max 10 items (grouped by file_type)
    grouped_batches: List[List[Image]] = []
    current_batch: List[Image] = []

    for img in all_images:
        if not current_batch:
            current_batch.append(img)
        elif len(current_batch) >= MAX_MEDIA_PER_ALBUM or current_batch[0].file_type != img.file_type:
            grouped_batches.append(current_batch)
            current_batch = [img]
        else:
            current_batch.append(img)

    if current_batch:
        grouped_batches.append(current_batch)

    delivered_count = 0
    for idx, batch in enumerate(grouped_batches):
        # Re-check cancellation before every Telegram media group.
        latest_order = await get_order_by_id(order_id)
        if not latest_order or latest_order.status == "Cancelled":
            logger.warning(f"[DELIVERY] Order #{order_id} cancelled during delivery; stopping remaining media groups.")
            if loader_chat_id and loader_reply_msg_id:
                try:
                    await bot.send_message(
                        chat_id=loader_chat_id,
                        text=f"❌ Order #{order_id} is already cancelled. Remaining delivery stopped.",
                        reply_to_message_id=loader_reply_msg_id
                    )
                except Exception:
                    pass
            return False
        media_group: List[MediaUnion] = []
        for b_idx, img in enumerate(batch):
            # First delivered image carries email, package and price details.
            item_caption = delivery_caption if (idx == 0 and b_idx == 0) else None

            if img.file_type == "document":
                media_group.append(InputMediaDocument(media=img.telegram_file_id, caption=item_caption))
            else:
                media_group.append(InputMediaPhoto(media=img.telegram_file_id, caption=item_caption))

        if idx > 0:
            await asyncio.sleep(1.0)

        sent_messages = await send_media_group_with_retry(
            bot=bot,
            chat_id=client_chat_id,
            media=media_group,
            reply_to_message_id=order.original_message_id if idx == 0 else None
        )
        if sent_messages is not None:
            delivered_count += len(batch)
            if idx == 0 and sent_messages:
                first_delivered_message_id = sent_messages[0].message_id

    # 2. Mark order status as Delivered in DB
    updated_order = await mark_order_delivered(order.id)
    if not updated_order or updated_order.status != "Delivered":
        logger.warning(f"[DELIVERY] Order #{order.id} was cancelled before delivery could be finalized.")
        return False
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    logger.info(f"[DELIVERY] Images sent | Order #{order.id} ({delivered_count}/{total_images} images) delivered to Client Group {client_chat_id}.")

    # 3. Reaction On Customer Order (Add ❤️ reaction to original customer order message in Client Group)
    if order.original_message_id and client_chat_id:
        cust_reacted = await safe_set_message_reaction(
            bot=bot,
            chat_id=client_chat_id,
            message_id=order.original_message_id,
            emoji="❤️",
            fallback_emoji=None,
            log_tag="[REACTION]"
        )
        if cust_reacted:
            logger.info("[REACTION] ❤️ Customer delivery completed")
        else:
            logger.warning("Reaction not supported.")

    # 4. Reaction On Loader Delivery Message & Plain Notice to Loader Group (NO Price UI in Loader Group!)
    target_loader_msg_id = loader_reply_msg_id or order.loader_message_id
    if loader_group_id and target_loader_msg_id:
        loader_reacted = await safe_set_message_reaction(
            bot=bot,
            chat_id=loader_group_id,
            message_id=target_loader_msg_id,
            emoji="❤️",
            fallback_emoji=None,
            log_tag="[REACTION]"
        )
        if loader_reacted:
            logger.info("[REACTION] ❤️ Loader delivery")
        else:
            logger.warning("Reaction not supported.")

        loader_notice = (
            f"✅ <b>DELIVERED</b>\n\n"
            f"<b>Order ID:</b>\n#{order.id}\n\n"
            f"<b>Images:</b>\n{total_images}\n\n"
            f"<b>Delivered:</b>\n{now_str}"
        )
        try:
            await bot.send_message(
                chat_id=loader_group_id,
                text=loader_notice,
                reply_to_message_id=target_loader_msg_id,
                parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"[DELIVERY] Failed to send loader delivery confirmation: {e}")

    # 5. Category A Only Price Workflow. Ledger replies directly to the delivered image.
    if order_category == "A" and client_chat_id:
        if matched_price and not order.price_msg_id:
            try:
                ledger = await post_category_a_ledger(
                    order_id=order.id,
                    client_chat_id=client_chat_id,
                    price_str=matched_price
                )
                if ledger:
                    price_text = (
                        f"Before {ledger['before']}$\n"
                        f"Now {ledger['now']}$\n"
                        f"Total {ledger['total']}$"
                    )
                    sent_price_msg = await bot.send_message(
                        chat_id=client_chat_id,
                        text=price_text,
                        reply_to_message_id=first_delivered_message_id or order.original_message_id
                    )
                    await update_order_price(order.id, matched_price, price_msg_id=sent_price_msg.message_id)
                    logger.info(
                        f"[LEDGER] Category A ledger posted in Client Group {client_chat_id} "
                        f"for Order #{order.id}: '{price_text}'"
                    )
                elif not order.price:
                    await update_order_price(order.id, matched_price)
            except Exception as e:
                logger.exception(f"[LEDGER] Failed to post Category A ledger for Order #{order.id}: {e}")
        elif matched_price and not order.price:
            await update_order_price(order.id, matched_price)

    # 6. Optional post-delivery cleanup
    if Config.DELETE_AFTER_DELIVERY:
        logger.info(f"DELETE_AFTER_DELIVERY enabled. Purging order #{order.id} for email: '{order.email}'")
        await delete_orders_by_email(order.email)

    return True


async def deliver_confirmed_package_batch(bot: Bot, batch_id: int) -> bool:
    """Sends only confirmed package images for a Category A delivery batch."""
    batch = await get_delivery_batch(batch_id)
    if not batch or batch.state != "confirmed" or not batch.order or batch.order.category != "A":
        return False
    order = batch.order
    if order.status == "Cancelled" or not order.client_chat_id:
        return False
    selected_ids = set(batch.selected_package_ids or [])
    packages = [p for p in order.packages if p.id in selected_ids and p.status != "Delivered"]
    image_map = {img.id: img for img in order.images}
    images = [image_map[i] for i in (batch.image_ids or []) if i in image_map]
    if not packages or not images or len(images) != len(batch.image_ids or []):
        await bot.send_message(chat_id=batch.loader_chat_id, text="❌ Delivery stopped: package or image data is missing.",
                               reply_to_message_id=batch.loader_reply_msg_id)
        return False
    if any(not p.price for p in packages):
        await bot.send_message(chat_id=batch.loader_chat_id, text="❌ Delivery stopped: a selected package has no saved price.",
                               reply_to_message_id=batch.loader_reply_msg_id)
        return False
    if not await claim_delivery_batch(batch_id):
        return False
    try:
        amount = sum((Decimal(str(p.price).replace("$", "").strip()) for p in packages), Decimal("0.00"))
        package_lines = "\n".join("✅ " + p.display_name + " — $" + str(p.price).replace("$", "").strip() for p in packages)
        caption = order.email + "\n\n📦 Delivered Packages\n" + package_lines + "\n\n💰 Total: $" + str(amount)
        grouped, current = [], []
        for img in images:
            if current and (len(current) >= MAX_MEDIA_PER_ALBUM or current[0].file_type != img.file_type):
                grouped.append(current)
                current = []
            current.append(img)
        if current:
            grouped.append(current)
        first_message_id = None
        for idx, group in enumerate(grouped):
            media = []
            for pos, img in enumerate(group):
                cap = caption if idx == 0 and pos == 0 else None
                if img.file_type == "document":
                    media.append(InputMediaDocument(media=img.telegram_file_id, caption=cap))
                else:
                    media.append(InputMediaPhoto(media=img.telegram_file_id, caption=cap))
            if idx:
                await asyncio.sleep(1)
            reply_id = order.original_message_id if idx == 0 else None
            if len(group) == 1:
                img = group[0]
                if img.file_type == "document":
                    sent_single = await bot.send_document(chat_id=order.client_chat_id,
                        document=img.telegram_file_id, caption=caption if idx == 0 else None,
                        reply_to_message_id=reply_id)
                else:
                    sent_single = await bot.send_photo(chat_id=order.client_chat_id,
                        photo=img.telegram_file_id, caption=caption if idx == 0 else None,
                        reply_to_message_id=reply_id)
                sent = [sent_single]
            else:
                sent = await send_media_group_with_retry(bot=bot, chat_id=order.client_chat_id, media=media,
                    reply_to_message_id=reply_id)
            if sent is None:
                raise RuntimeError("Telegram did not confirm every media group.")
            if idx == 0 and sent:
                first_message_id = sent[0].message_id
        completed = await complete_delivery_batch(batch_id)
        if not completed:
            raise RuntimeError("Could not finalize package delivery status.")
        try:
            ledger = await post_category_a_ledger(order_id=-(1_000_000_000_000 + batch_id),
                client_chat_id=order.client_chat_id, price_str=str(amount))
            if ledger:
                price_parts = [
                    format(Decimal(str(p.price).replace("$", "").strip()).normalize(), "f")
                    for p in packages
                ]
                now_expression = "+".join(price_parts) + "=" + ledger["now"]
                ledger_text = (
                    "Before: " + ledger["before"]
                    + "\nNow: " + now_expression
                    + "\nTotal: " + ledger["total"]
                )
                await bot.send_message(chat_id=order.client_chat_id, text=ledger_text,
                    reply_to_message_id=first_message_id or order.original_message_id)
            elif amount:
                logger.warning("[LEDGER] Ledger posting missing/already exists for batch #%s", batch_id)
        except Exception:
            logger.exception("[LEDGER] Batch #%s was delivered but ledger notification failed.", batch_id)
        if completed["all_delivered"] and order.original_message_id:
            await safe_set_message_reaction(bot=bot, chat_id=order.client_chat_id,
                message_id=order.original_message_id, emoji="❤️", fallback_emoji=None, log_tag="[REACTION]")
        await safe_set_message_reaction(bot=bot, chat_id=batch.loader_chat_id,
            message_id=batch.loader_reply_msg_id, emoji="❤️", fallback_emoji=None, log_tag="[REACTION]")
        label = "ALL PACKAGES DELIVERED" if completed["all_delivered"] else "PARTIAL DELIVERY COMPLETED"
        try:
            await bot.send_message(chat_id=batch.loader_chat_id,
                text=("✅ <b>" + label + "</b>\n\n<b>Order:</b> #" + str(order.id) + "\n"
                      + "<b>Packages:</b> " + ", ".join(completed["package_names"]) + "\n"
                      + "<b>Images:</b> " + str(completed["image_count"])),
                reply_to_message_id=batch.loader_reply_msg_id, parse_mode="HTML")
        except Exception:
            logger.exception("[DELIVERY] Loader completion notice failed for batch #%s", batch_id)
        return True
    except Exception:
        logger.exception("[DELIVERY] Package batch #%s failed.", batch_id)
        # Telegram may already have accepted an earlier media group.
        # Lock uncertain deliveries for admin review instead of allowing duplicates.
        await mark_delivery_batch_needs_review(batch_id)
        try:
            await bot.send_message(chat_id=batch.loader_chat_id,
                text="❌ Delivery status is uncertain. Batch locked for admin review; do not retry to avoid duplicate delivery.",
                reply_to_message_id=batch.loader_reply_msg_id)
        except Exception:
            pass
        return False

async def deliver_images_for_email(
    bot: Bot,
    chat_id: int,
    email: str,
    reply_to_message_id: Optional[int] = None
) -> bool:
    """Finds pending orders for email and delivers them to target chat (used by /resend)."""
    email_clean = email.lower().strip()
    orders = await get_all_orders_by_email(email_clean)

    if not orders:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ No orders found for this email.",
                reply_to_message_id=reply_to_message_id
            )
        except Exception:
            pass
        return False

    success = False
    for order in orders:
        res = await deliver_order_by_id(
            bot=bot,
            order_id=order.id,
            target_delivery_chat_id=chat_id
        )
        if res:
            success = True

    return success
