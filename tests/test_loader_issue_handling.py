import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import handlers


CLIENT_CHAT_ID = -100555000111222
LOADER_CHAT_ID = -100555000333444


def make_loader_update(text, *, image=False, status="Pending"):
    user = SimpleNamespace(id=7001)
    chat = SimpleNamespace(id=LOADER_CHAT_ID, title="Loader")
    reply = SimpleNamespace(message_id=4001, text="Order #12", caption=None)
    message = MagicMock()
    message.message_id = 4002
    message.text = text
    message.caption = None
    message.reply_to_message = reply
    message.photo = [SimpleNamespace(file_id="photo-id")] if image else None
    message.document = None
    message.media_group_id = None
    message.reply_text = AsyncMock()
    order = SimpleNamespace(
        id=12, client_chat_id=CLIENT_CHAT_ID, original_message_id=3001,
        status=status, email="client@example.com"
    )
    update = SimpleNamespace(
        effective_message=message, effective_chat=chat, effective_user=user
    )
    context = SimpleNamespace(bot=MagicMock())
    context.bot.send_message = AsyncMock()
    context.bot.copy_message = AsyncMock()
    return update, context, message, order


class TestLoaderIssueHandling(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved_settings = dict(handlers.BOT_SETTINGS)
        self.saved_loaders = dict(handlers.LOADERS_CACHE)
        handlers.BOT_SETTINGS["delivery_group_id"] = LOADER_CHAT_ID
        handlers.BOT_SETTINGS["source_group_id"] = CLIENT_CHAT_ID
        handlers.LOADERS_CACHE.clear()

    async def asyncTearDown(self):
        handlers.BOT_SETTINGS.clear()
        handlers.BOT_SETTINGS.update(self.saved_settings)
        handlers.LOADERS_CACHE.clear()
        handlers.LOADERS_CACHE.update(self.saved_loaders)

    def _patch_common(self, order, safe_cancel_result=(None, True)):
        patches = [
            patch.object(handlers, "is_delivery_user", return_value=True),
            patch.object(handlers, "get_order_by_loader_msg_id", new=AsyncMock(return_value=order)),
            patch.object(handlers, "cancel_order_for_loader_issue", new=AsyncMock(return_value=safe_cancel_result)),
            patch.object(handlers, "safe_set_message_reaction", new=AsyncMock()),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return patches

    async def test_wrong_password_reacts_to_actual_loader_report_and_client_order(self):
        update, context, message, order = make_loader_update("Wrong Password")
        self._patch_common(order)
        with patch.object(handlers, "cancel_order_for_loader_issue", new=AsyncMock(return_value=(order, True))) as cancel:
            with patch.object(handlers, "safe_set_message_reaction", new=AsyncMock()) as react:
                await handlers.delivery_group_handler(update, context)
        cancel.assert_awaited_once_with(order.id)
        targets = {(c.kwargs["chat_id"], c.kwargs["message_id"]) for c in react.await_args_list}
        self.assertIn((LOADER_CHAT_ID, message.message_id), targets)
        self.assertIn((CLIENT_CHAT_ID, order.original_message_id), targets)
        context.bot.send_message.assert_awaited_once()

    async def test_delivered_package_order_is_cancelled_and_flagged(self):
        update, context, message, order = make_loader_update("Wrong Password", status="Delivered")
        self._patch_common(order)
        with patch.object(handlers, "cancel_order_for_loader_issue", new=AsyncMock(return_value=(order, False))) as cancel:
            await handlers.delivery_group_handler(update, context)
        cancel.assert_awaited_once_with(order.id)
        self.assertIn("cancelled due to wrong password", context.bot.send_message.await_args.kwargs["text"])

    async def test_2fa_text_does_not_cancel_and_notifies_client(self):
        update, context, message, order = make_loader_update("2FA issue")
        self._patch_common(order)
        with patch.object(handlers, "cancel_order_for_loader_issue", new=AsyncMock()) as cancel:
            with patch.object(handlers, "safe_set_message_reaction", new=AsyncMock()) as react:
                await handlers.delivery_group_handler(update, context)
        cancel.assert_awaited_once_with(order.id)
        context.bot.send_message.assert_awaited_once()
        targets = {(c.kwargs["chat_id"], c.kwargs["message_id"]) for c in react.await_args_list}
        self.assertIn((LOADER_CHAT_ID, message.message_id), targets)
        self.assertIn((CLIENT_CHAT_ID, order.original_message_id), targets)

    async def test_2fa_image_does_not_cancel_and_is_copied_to_client(self):
        update, context, message, order = make_loader_update("2FA issue", image=True)
        self._patch_common(order)
        with patch.object(handlers, "cancel_order_for_loader_issue", new=AsyncMock()) as cancel:
            await handlers.delivery_group_handler(update, context)
        cancel.assert_awaited_once_with(order.id)
        context.bot.copy_message.assert_awaited_once()
        self.assertEqual(context.bot.copy_message.await_args.kwargs["chat_id"], CLIENT_CHAT_ID)

    async def test_other_wrong_details_also_cancel_order(self):
        update, context, message, order = make_loader_update("Wrong Email")
        self._patch_common(order)
        with patch.object(handlers, "cancel_order_for_loader_issue", new=AsyncMock(return_value=(order, True))) as cancel:
            await handlers.delivery_group_handler(update, context)
        cancel.assert_awaited_once_with(order.id)
        self.assertIn("incorrect details", context.bot.send_message.await_args.kwargs["text"])

    async def test_no_event_uses_actual_loader_message_for_reaction(self):
        update, context, message, order = make_loader_update("No Event")
        self._patch_common(order)
        with patch.object(handlers, "cancel_order_for_loader_issue", new=AsyncMock(return_value=(order, True))) as cancel:
            with patch.object(handlers, "safe_set_message_reaction", new=AsyncMock()) as react:
                await handlers.delivery_group_handler(update, context)
        cancel.assert_awaited_once_with(order.id)
        targets = {(c.kwargs["chat_id"], c.kwargs["message_id"]) for c in react.await_args_list}
        self.assertIn((LOADER_CHAT_ID, message.message_id), targets)
        self.assertIn((CLIENT_CHAT_ID, order.original_message_id), targets)


if __name__ == "__main__":
    unittest.main()
