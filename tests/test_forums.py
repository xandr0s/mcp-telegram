"""Exercise forum MCP calls offline with real Telethon request types."""

import json

from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from mcp.server.fastmcp.exceptions import ToolError
from telethon import functions, types, utils

from mcp_telegram import server


class ForumTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat = types.Channel(
            123,
            "Lab",
            types.ChatPhotoEmpty(),
            None,
            access_hash=42,
            megagroup=True,
            forum=True,
        )
        self.cid = utils.get_peer_id(self.chat)
        self.bot = types.User(7, bot=True, access_hash=77)
        self.client = AsyncMock()
        self.client.get_peer_id.side_effect = utils.get_peer_id
        self.client.get_entity.side_effect = lambda x: (
            self.chat if x == self.cid else self.bot
        )
        self.topic = Mock(
            spec=types.ForumTopic, id=8, title="CI", top_message=21, date=None
        )
        self.page = NS(
            topics=[self.topic],
            order_by_create_date=False,
            messages=[NS(id=21, date=datetime(2026, 1, 1, tzinfo=timezone.utc))],
        )
        client = patch.object(server.tg, "_client", self.client)
        client.start()
        self.addCleanup(client.stop)

    async def call(self, tool, **args):
        if tool != "create_forum":
            args["chat_id"] = self.cid
        result = await server.mcp.call_tool(tool, args)
        content = result[0] if isinstance(result, tuple) else result
        return json.loads(content[0].text)

    async def test_preview_never_writes(self):
        self.client.return_value = self.page
        for name, args in [
            ("create_forum", dict(title="Lab")),
            ("create_forum_topic", dict(title="CI")),
            ("invite_forum_bot", dict(bot="@bot")),
            ("set_topic_notifications", dict(topic_id=8, mode="mute")),
        ]:
            self.assertFalse((await self.call(name, **args))["applied"])
        self.client.assert_awaited_once()
        self.assertIsInstance(
            self.client.call_args.args[0], functions.messages.GetForumTopicsByIDRequest
        )

    async def test_create_and_list(self):
        self.client.return_value = NS(chats=[self.chat])
        result = await self.call("create_forum", title="Lab", dry_run=False)
        self.assertEqual(result["chat_id"], self.cid)
        req = self.client.call_args.args[0]
        self.assertTrue(req.megagroup and req.forum and not req.broadcast)
        message = NS(
            id=8,
            peer_id=types.PeerChannel(123),
            action=types.MessageActionTopicCreate("CI", 1),
        )
        self.client.return_value = NS(updates=[NS(), NS(message=message)])
        result = await self.call("create_forum_topic", title="CI", dry_run=False)
        self.assertEqual(result["topic_id"], 8)
        self.client.return_value = self.page
        result = await self.call("list_forum_topics")
        self.assertEqual(result["topics"], [{"topic_id": 8, "title": "CI"}])
        self.assertEqual(result["next"]["offset_id"], 21)
        self.client.return_value = NS(topics=[])
        self.assertIsNone(
            (await self.call("list_forum_topics", **result["next"]))["next"]
        )

    async def test_invalid_targets(self):
        self.bot.bot = False
        with self.assertRaisesRegex(ToolError, "active Telegram bot"):
            await self.call("invite_forum_bot", bot="7", dry_run=False)
        self.chat.forum = False
        with self.assertRaisesRegex(ToolError, "forum supergroup"):
            await self.call("create_forum_topic", title="CI", dry_run=False)
        self.client.assert_not_awaited()

    async def test_partial_invitation_is_not_success(self):
        self.client.return_value = NS(missing_invitees=[7])
        with self.assertRaisesRegex(ToolError, "did not add"):
            await self.call("invite_forum_bot", bot="7", dry_run=False)
        self.client.return_value = NS(missing_invitees=[])
        result = await self.call("invite_forum_bot", bot="7", dry_run=False)
        self.assertEqual(result["bot_id"], 7)
        self.assertTrue(result["applied"])

    async def test_modes_only_affect_the_requested_topic(self):
        for mode in ("default", "silent", "mute"):
            self.client.side_effect = [self.page, True]
            await self.call(
                "set_topic_notifications", topic_id=8, mode=mode, dry_run=False
            )
            req = self.client.call_args.args[0]
            self.assertEqual(req.peer.top_msg_id, 8)
            self.assertEqual(req.peer.peer.channel_id, 123)
            self.assertEqual(req.settings.mute_until.timestamp() > 0, mode == "mute")
            self.assertEqual(
                isinstance(req.settings.sound, types.NotificationSoundNone),
                mode == "silent",
            )
            bytes(req)
