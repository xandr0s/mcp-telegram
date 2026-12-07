"""The dialog returned with messages must report real send permissions."""

from datetime import datetime, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock

from telethon import types
from telethon.tl import custom

from mcp_telegram.telegram import Telegram


async def _no_messages(*_args, **_kwargs):
    return
    yield


def _group(megagroup: bool = True) -> types.Channel:
    return types.Channel(
        id=12,
        title="Group",
        photo=types.ChatPhotoEmpty(),
        date=None,
        megagroup=megagroup,
        broadcast=not megagroup,
    )


def _telegram(entity: types.Channel, me: object, defaults: object) -> Telegram:
    tg = object.__new__(Telegram)
    tg._client = AsyncMock()
    tg._client.get_entity.return_value = entity
    tg._client.get_permissions.side_effect = [me, defaults]
    tg._client.iter_messages = MagicMock(side_effect=_no_messages)
    return tg


class TestGetMessagesDialog(IsolatedAsyncioTestCase):
    async def test_member_of_writable_group_can_send(self):
        member = custom.ParticipantPermissions(
            types.ChannelParticipant(
                user_id=1, date=datetime(2024, 1, 1, tzinfo=timezone.utc)
            ),
            False,
        )
        tg = _telegram(_group(), member, types.ChatBannedRights(until_date=None))
        result = await tg.get_messages(-1000000000012, limit=5)
        self.assertTrue(result.dialog.can_send_message)

    async def test_member_of_read_only_group_cannot_send(self):
        member = custom.ParticipantPermissions(
            types.ChannelParticipant(
                user_id=1, date=datetime(2024, 1, 1, tzinfo=timezone.utc)
            ),
            False,
        )
        read_only = types.ChatBannedRights(until_date=None, send_messages=True)
        tg = _telegram(_group(), member, read_only)
        result = await tg.get_messages(-1000000000012, limit=5)
        self.assertFalse(result.dialog.can_send_message)
