"""Scheduled messages: send time parsing and the Telethon calls behind them."""

from datetime import datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from mcp.server.fastmcp.exceptions import ToolError
from telethon import types
from telethon.tl import functions, patched

from mcp_telegram import server
from mcp_telegram.telegram import Telegram
from mcp_telegram.types import Message
from mcp_telegram.utils import parse_schedule

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
AT = datetime(2026, 12, 8, 19, 17, tzinfo=timezone.utc)


def _message(message_id: int, date: datetime) -> patched.Message:
    return patched.Message(
        id=message_id, peer_id=types.PeerUser(1), date=date, message="hi", out=True
    )


def _telegram() -> Telegram:
    tg = object.__new__(Telegram)
    tg._client = AsyncMock()
    return tg


class TestParseSchedule(TestCase):
    def test_utc_designator(self):
        self.assertEqual(parse_schedule("2026-12-08T19:17:00Z", now=NOW), AT)

    def test_offset_is_the_same_instant(self):
        self.assertEqual(parse_schedule("2026-12-08T22:17:00+03:00", now=NOW), AT)

    def test_past_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "in the future"):
            parse_schedule("2026-12-07T11:59:00Z", now=NOW)

    def test_now_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "in the future"):
            parse_schedule("2026-12-07T12:00:00Z", now=NOW)

    def test_missing_time_zone_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "time zone"):
            parse_schedule("2026-12-08T19:17:00", now=NOW)

    def test_more_than_365_days_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "365 days"):
            parse_schedule("2027-12-07T12:01:00Z", now=NOW)

    def test_exactly_365_days_is_accepted(self):
        self.assertEqual(
            parse_schedule("2027-12-07T12:00:00Z", now=NOW),
            NOW + timedelta(days=365),
        )

    def test_not_rfc3339_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "RFC 3339"):
            parse_schedule("tomorrow 19:17", now=NOW)


class TestScheduledClient(IsolatedAsyncioTestCase):
    async def test_send_passes_schedule_to_telethon(self):
        tg = _telegram()
        tg._client.send_message.return_value = _message(7, AT)
        sent = await tg.send_message("me", "hi", schedule=AT)
        self.assertEqual(tg._client.send_message.await_args.kwargs["schedule"], AT)
        self.assertEqual([(m.message_id, m.date) for m in sent], [(7, AT)])

    async def test_send_without_schedule_sends_now(self):
        tg = _telegram()
        tg._client.send_message.return_value = _message(8, NOW)
        await tg.send_message("me", "hi")
        self.assertIsNone(tg._client.send_message.await_args.kwargs["schedule"])

    async def test_list_reads_scheduled_history_soonest_first(self):
        later, sooner = _message(2, AT + timedelta(hours=1)), _message(3, AT)

        async def scheduled(*_args, **_kwargs):
            yield later
            yield sooner

        tg = _telegram()
        tg._client.iter_messages = MagicMock(side_effect=scheduled)
        result = await tg.get_scheduled_messages("me")
        tg._client.iter_messages.assert_called_once_with("me", scheduled=True)
        self.assertEqual([m.message_id for m in result], [3, 2])

    async def test_delete_uses_scheduled_request(self):
        tg = _telegram()
        peer = types.InputPeerSelf()
        tg._client.get_input_entity.return_value = peer
        await tg.delete_scheduled_messages("me", [3, 2])
        request = tg._client.await_args.args[0]
        self.assertIsInstance(
            request, functions.messages.DeleteScheduledMessagesRequest
        )
        self.assertEqual((request.peer, request.id), (peer, [3, 2]))


class TestScheduledTools(IsolatedAsyncioTestCase):
    async def test_send_reports_id_and_time(self):
        when = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(microsecond=0)
        sent = Message(message_id=7, outgoing=True, date=when)
        with patch.object(server.tg, "send_message", new_callable=AsyncMock) as send:
            send.return_value = [sent]
            result = await server.mcp.call_tool(
                "send_message",
                {"entity": "me", "message": "hi", "schedule": when.isoformat()},
            )
        self.assertEqual(send.await_args.kwargs["schedule"], when)
        content = result[0] if isinstance(result, tuple) else result
        self.assertIn("id 7", content[0].text)
        self.assertIn(when.isoformat(), content[0].text)

    async def test_bad_schedule_sends_nothing(self):
        with patch.object(server.tg, "send_message", new_callable=AsyncMock) as send:
            with self.assertRaisesRegex(ToolError, "time zone"):
                await server.mcp.call_tool(
                    "send_message",
                    {"entity": "me", "message": "hi", "schedule": "2030-01-01T10:00"},
                )
        send.assert_not_awaited()


def _scheduled_chat(*messages: patched.Message) -> Telegram:
    """A client whose chat has exactly these scheduled messages."""

    async def scheduled(*_args, **_kwargs):
        for message in messages:
            yield message

    tg = _telegram()
    tg._client.iter_messages = MagicMock(side_effect=scheduled)
    tg._client.get_input_entity.return_value = types.InputPeerSelf()
    return tg


class TestEditScheduledClient(IsolatedAsyncioTestCase):
    async def test_new_text_keeps_send_time(self):
        tg = _scheduled_chat(_message(5, AT))
        await tg.edit_scheduled_message("me", 5, message="new text")
        tg._client.edit_message.assert_awaited_once_with(
            "me", 5, "new text", schedule=AT
        )

    async def test_new_time_keeps_text(self):
        later = AT + timedelta(days=1)
        tg = _scheduled_chat(_message(5, AT))
        await tg.edit_scheduled_message("me", 5, schedule=later)
        tg._client.edit_message.assert_not_awaited()
        request = tg._client.await_args.args[0]
        self.assertIsInstance(request, functions.messages.EditMessageRequest)
        self.assertEqual((request.id, request.schedule_date), (5, later))
        self.assertIsNone(request.message)
        self.assertIsNone(request.entities)

    async def test_unknown_id_changes_nothing(self):
        tg = _scheduled_chat(_message(5, AT))
        with self.assertRaisesRegex(ValueError, "No scheduled message 9"):
            await tg.edit_scheduled_message("me", 9, message="new text")
        tg._client.edit_message.assert_not_awaited()
        tg._client.assert_not_awaited()

    async def test_nothing_to_change_is_rejected(self):
        tg = _scheduled_chat(_message(5, AT))
        with self.assertRaisesRegex(ValueError, "Nothing to change"):
            await tg.edit_scheduled_message("me", 5)
        tg._client.iter_messages.assert_not_called()


class TestEditScheduledTool(IsolatedAsyncioTestCase):
    async def test_reports_id_and_time(self):
        edited = Message(message_id=5, outgoing=True, date=AT)
        with patch.object(
            server.tg, "edit_scheduled_message", new_callable=AsyncMock
        ) as edit:
            edit.return_value = edited
            result = await server.mcp.call_tool(
                "edit_scheduled_message",
                {"entity": "me", "message_id": 5, "message": "new text"},
            )
        edit.assert_awaited_once_with("me", 5, message="new text", schedule=None)
        content = result[0] if isinstance(result, tuple) else result
        self.assertIn("id 5", content[0].text)
        self.assertIn(AT.isoformat(), content[0].text)

    async def test_bad_schedule_edits_nothing(self):
        with patch.object(
            server.tg, "edit_scheduled_message", new_callable=AsyncMock
        ) as edit:
            with self.assertRaisesRegex(ToolError, "in the future"):
                await server.mcp.call_tool(
                    "edit_scheduled_message",
                    {"entity": "me", "message_id": 5, "schedule": "2020-01-01T00:00Z"},
                )
        edit.assert_not_awaited()
