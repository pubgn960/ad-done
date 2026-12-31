import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import handlers


class TestMoveOrderCommand(unittest.IsolatedAsyncioTestCase):
    async def test_reply_moves_active_loader_order_to_payment_group(self):
        order = SimpleNamespace(
            id=808,
            loader_group_id=-100111,
            status="Pending",
            email="client@example.com",
            package="5000 CP | 2400 CP",
        )
        message = SimpleNamespace(
            reply_to_message=SimpleNamespace(message_id=9001),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=-100111, title="Loader A"),
            effective_user=SimpleNamespace(id=12345),
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        context = SimpleNamespace(bot=bot)

        with (
            patch.object(handlers, "is_delivery_user", return_value=True),
            patch.object(handlers, "get_order_by_loader_msg_id", new=AsyncMock(return_value=order)),
            patch.object(handlers, "clear_order_loader_assignment", new=AsyncMock(return_value=True)) as clear_assignment,
            patch.object(handlers, "update_order_status", new=AsyncMock()) as update_status,
            patch.object(handlers, "safe_set_message_reaction", new=AsyncMock(return_value=True)) as react,
            patch.dict(handlers.BOT_SETTINGS, {"payment_review_group_id": -100222, "delivery_group_id": -100111}),
        ):
            await handlers.move_order_command(update, context)

        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], -100222)
        self.assertIn("#808", bot.send_message.await_args.kwargs["text"])
        clear_assignment.assert_awaited_once_with(808)
        update_status.assert_awaited_once_with(808, "Pending")
        message.reply_text.assert_awaited_once()
        self.assertEqual(message.reply_text.await_args.args[0], "Order Moved ✅")
        react.assert_awaited_once_with(bot, -100111, 9001, emoji="👎", log_tag="[MOVE]")

    async def test_command_requires_reply_to_order_card(self):
        message = SimpleNamespace(reply_to_message=None, reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=-100111, title="Loader A"),
            effective_user=SimpleNamespace(id=12345),
        )
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))

        with patch.object(handlers, "is_delivery_user", return_value=True), patch.dict(handlers.BOT_SETTINGS, {"delivery_group_id": -100111}):
            await handlers.move_order_command(update, context)

        message.reply_text.assert_awaited_once()
        self.assertIn("reply", message.reply_text.await_args.args[0].lower())
        context.bot.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
