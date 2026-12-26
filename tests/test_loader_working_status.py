"""Tests for loader open/close announcements to Category A client groups only."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import handlers
from database import BOT_SETTINGS, CLIENT_GROUPS_CACHE
from handlers import loader_working_status_command


class TestLoaderWorkingStatusCommand(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved_delivery_group = BOT_SETTINGS.get("delivery_group_id")
        self.saved_source_group = BOT_SETTINGS.get("source_group_id")
        self.saved_cache = dict(CLIENT_GROUPS_CACHE)
        BOT_SETTINGS["delivery_group_id"] = -1007000000001
        BOT_SETTINGS["source_group_id"] = -1007000000002
        CLIENT_GROUPS_CACHE.clear()
        CLIENT_GROUPS_CACHE.update({
            -1007000000002: "A",
            -1007000000003: "A",
            -1007000000004: "B",
        })

        self.update = MagicMock()
        self.update.effective_chat.id = -1007000000001
        self.update.effective_user.id = 7000000001
        self.update.effective_message.text = "/close"
        self.update.effective_message.reply_text = AsyncMock()

        self.context = MagicMock()
        self.context.bot.send_message = AsyncMock()

    async def asyncTearDown(self):
        BOT_SETTINGS["delivery_group_id"] = self.saved_delivery_group
        BOT_SETTINGS["source_group_id"] = self.saved_source_group
        CLIENT_GROUPS_CACHE.clear()
        CLIENT_GROUPS_CACHE.update(self.saved_cache)

    async def test_close_broadcasts_only_to_category_a(self):
        with patch.object(handlers, "is_delivery_user", return_value=True):
            await loader_working_status_command(self.update, self.context)

        sent_ids = {
            call.kwargs["chat_id"]
            for call in self.context.bot.send_message.await_args_list
        }
        self.assertEqual(sent_ids, {-1007000000002, -1007000000003})
        self.assertEqual(self.context.bot.send_message.await_count, 2)
        self.assertIn("closed", self.context.bot.send_message.await_args_list[0].kwargs["text"].lower())

    async def test_open_broadcasts_working_message(self):
        self.update.effective_message.text = "/open"
        with patch.object(handlers, "is_delivery_user", return_value=True):
            await loader_working_status_command(self.update, self.context)

        self.assertEqual(self.context.bot.send_message.await_count, 2)
        self.assertTrue(all(
            "working now" in call.kwargs["text"].lower()
            for call in self.context.bot.send_message.await_args_list
        ))

    async def test_unauthorized_user_cannot_broadcast(self):
        with patch.object(handlers, "is_delivery_user", return_value=False):
            await loader_working_status_command(self.update, self.context)

        self.context.bot.send_message.assert_not_awaited()
        self.update.effective_message.reply_text.assert_awaited_once()

    async def test_command_from_non_loader_group_is_rejected(self):
        self.update.effective_chat.id = -1007000000099
        with patch.object(handlers, "is_delivery_user", return_value=True):
            await loader_working_status_command(self.update, self.context)

        self.context.bot.send_message.assert_not_awaited()
        self.update.effective_message.reply_text.assert_awaited_once()
