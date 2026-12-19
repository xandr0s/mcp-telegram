"""MCP Telegram Server."""

import asyncio

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from mcp_telegram.telegram import Telegram
from mcp_telegram.types import (
    Dialog,
    DownloadedMedia,
    MemberTagResult,
    Message,
    Messages,
)
from mcp_telegram.utils import parse_entity, parse_schedule

_client_lock = asyncio.Lock()
_active_sessions = 0


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[None]:
    """Lifespan manager for the app.

    Connects to Telegram for the first session and disconnects once the last
    one is gone.

    This runs per MCP session, while `tg` holds a single client for the whole
    process. Connecting and disconnecting per session therefore tore the
    connection out from under the sessions that were still using it: under
    streamable HTTP, where clients come and go, every session teardown showed
    up as a telethon reconnect ("Server closed the connection: 0 bytes read").
    With stdio there is exactly one session, so the behaviour is unchanged.
    """
    global _active_sessions

    async with _client_lock:
        tg.create_client()
        if not tg.client.is_connected():
            await tg.client.connect()
        _active_sessions += 1
    try:
        yield
    finally:
        async with _client_lock:
            _active_sessions -= 1
            if _active_sessions == 0:
                await tg.client.disconnect()  # type: ignore


tg = Telegram()
mcp = FastMCP(
    "mcp-telegram",
    lifespan=app_lifespan,
)


@mcp.tool()
async def create_forum(title: str, dry_run: bool = True) -> dict[str, Any]:
    """Create a private Telegram supergroup with topics. Preview by default.

    Obtain explicit approval before applying. Not idempotent: check search_dialogs
    before retrying after an uncertain result. Returns a marked chat_id on success.
    """
    return await tg.create_forum(title, dry_run)


@mcp.tool()
async def list_forum_topics(
    chat_id: int,
    offset_topic: int = 0,
    offset_id: int = 0,
    offset_date: datetime | None = None,
) -> dict[str, Any]:
    """List topic IDs and titles in a forum. Pass next as offsets until empty."""
    return await tg.list_forum_topics(chat_id, offset_topic, offset_id, offset_date)


@mcp.tool()
async def create_forum_topic(
    chat_id: int, title: str, dry_run: bool = True
) -> dict[str, Any]:
    """Preview or create a topic after explicit approval of chat and title.

    Use the marked chat ID. Check list_forum_topics before retrying a write.
    """
    return await tg.create_forum_topic(chat_id, title, dry_run)


@mcp.tool()
async def invite_forum_bot(
    chat_id: int, bot: str, dry_run: bool = True
) -> dict[str, Any]:
    """Preview a bot by username or ID. Invite without granting admin rights.

    Apply only with the approved marked chat ID and numeric bot ID from preview.
    """
    return await tg.invite_forum_bot(chat_id, parse_entity(bot), dry_run)


@mcp.tool()
async def set_topic_notifications(
    chat_id: int,
    topic_id: int,
    mode: Literal["default", "silent", "mute"],
    dry_run: bool = True,
) -> dict[str, Any]:
    """Preview or change the connected user's notifications for one forum topic.

    Obtain approval for the exact chat, topic and mode. Default unmutes with
    standard sound, silent unmutes without sound, mute disables notifications.
    """
    return await tg.set_topic_notifications(chat_id, topic_id, mode, dry_run)


@mcp.tool()
async def list_chat_members(
    entity: str, offset: int = 0, limit: int = 200
) -> dict[str, Any]:
    """Read a page of supergroup members without changing the chat.

    Returns IDs, names, usernames, visible phones, bot/deleted flags and tags.
    Advance offset by returned_count until total is reached or an empty page.
    Check unique IDs against total and participants_count for completeness.
    Visibility may be limited by Telegram. limit is 1..200; offset starts at 0.
    """
    return await tg.list_chat_members(parse_entity(entity), offset=offset, limit=limit)


@mcp.tool()
async def resolve_phone(phone: str) -> dict[str, Any]:
    """Read-only lookup of a Telegram account by international phone number.

    This performs one Telegram contacts.resolvePhone request and never imports,
    adds, edits, or messages contacts. Telegram may return not_found for a
    number that is private or not registered.
    """
    return await tg.resolve_phone(phone)


@mcp.tool()
async def set_member_tag(
    entity: str, member: str, tag: str, dry_run: bool = True
) -> MemberTagResult:
    """Preview, set or remove a member tag in a basic group or supergroup.

    Uses the connected Telegram account without changing administrator rights.
    Changing another user's tag requires the manage_ranks administrator right.
    Obtain explicit approval for the exact chat, member and tag before applying.

    Args:
        entity: Group username or marked numeric chat ID, as a string.
        member: User username or numeric user ID, as a string.
        tag: Up to 16 characters, without emoji. Empty string removes the tag.
        dry_run: Defaults to true: resolve identities, without writing. Does not
            verify membership, rights or server-side tag validation. Use the
            returned numeric IDs with false to apply an approved change.

    Returns:
        Resolved chat_id, user_id, tag and applied. Telegram errors propagate;
        applied is true only after a successful write.
    """
    return await tg.set_member_tag(
        parse_entity(entity), parse_entity(member), tag, dry_run=dry_run
    )


@mcp.tool()
async def send_message(
    entity: str,
    message: str = "",
    file_path: list[str] | None = None,
    reply_to: int | None = None,
    schedule: str | None = None,
) -> str:
    """Send a message to a Telegram user, group, or channel.

    It allows sending text messages to any Telegram entity identified by `entity`.

    !IMPORTANT: If you are not sure about the entity, use the `search_dialogs`
    tool and ask the user to select the correct entity from the list.

    Args:
        entity (`str`): The identifier of where to send the message.
            This can be a Telegram chat ID, a username, a phone number
            (in format '+1234567890'), or a group/channel username. The special
            value "me" can be used to send a message to yourself.

        message (`str`, optional): The text message to be sent.
            The message supports Markdown formatting including **bold**, __italic__,
            `monospace`, and [URL](links). The maximum length for a message is 35,000
            bytes or 4,096 characters.

        file_path (`list[str]`, optional): The list of paths to the files to be sent.

        reply_to (`int`, optional): The message ID to reply to.

        schedule (`str`, optional): When Telegram should send the message, as
            RFC 3339 with an offset: '2026-12-08T19:17:00Z' or
            '2026-12-08T22:17:00+03:00'. Must be in the future and at most 365
            days ahead. Until then the message sits in the chat's scheduled
            list (`get_scheduled_messages`, `delete_scheduled_messages`). Sent
            to "me", it works as a reminder. Without it, sends now.

    Returns:
        `str`:
            A success message if sent; for a scheduled message, its ID and the
            send time Telegram accepted.
    """

    _entity = parse_entity(entity)
    _schedule = parse_schedule(schedule) if schedule is not None else None

    sent = await tg.send_message(
        _entity,
        message,
        file_path=file_path,
        reply_to=reply_to,
        schedule=_schedule,
    )

    if _schedule is None:
        return f"Message sent to {entity}"
    if not sent:
        return (
            f"Message scheduled in {entity}, but Telegram returned no ID: "
            "check get_scheduled_messages"
        )
    ids = ", ".join(str(m.message_id) for m in sent)
    when = sent[0].date.isoformat() if sent[0].date else _schedule.isoformat()
    return f"Message scheduled in {entity}: id {ids}, sends at {when}"


@mcp.tool()
async def edit_message(entity: str, message_id: int, message: str) -> str:
    """Edit a message from a specific entity.

    Edits a message from a specific entity.

    !IMPORTANT: If the entity is not found, it will return an error message.
    If you are not sure about the entity, use the `search_dialogs`
    tool and ask the user to select the correct entity from the list.
    If you are not sure about the message ID, use the `get_messages`
    tool to get the message ID.

    Args:
        entity (`str`): The identifier of the entity.
        message_id (`int`): The ID of the message to edit.
        message (`str`): The message to edit the message to.

    Returns:
        `str`:
            A success message if edited, or an error message if failed.
    """

    _entity = parse_entity(entity)

    await tg.edit_message(_entity, message_id, message)

    return f"Message edited in {entity}"


@mcp.tool()
async def delete_message(entity: str, message_ids: list[int]) -> str:
    """Delete messages from a specific entity.

    Deletes messages from a specific entity.

    !IMPORTANT: If the entity is not found, it will return an error message.
    If you are not sure about the entity, use the `search_dialogs`
    tool and ask the user to select the correct entity from the list.
    If you are not sure about the message IDs, use the `get_messages`
    tool to get the message IDs.

    Args:
        entity (`str`): The identifier of the entity.
        message_ids (`list[int]`): The IDs of the messages to delete.

    Returns:
        `str`:
            A success message if deleted, or an error message if failed.
    """

    _entity = parse_entity(entity)

    await tg.delete_message(_entity, message_ids)

    return f"Messages deleted from {entity}"


@mcp.tool()
async def get_scheduled_messages(entity: str) -> list[Message]:
    """List the messages scheduled in a chat and not yet sent, soonest first.

    Args:
        entity (`str`): The chat: ID, username, phone number, or "me".

    Returns:
        `list[Message]`: Scheduled messages; `date` is when Telegram sends each.
    """
    return await tg.get_scheduled_messages(parse_entity(entity))


@mcp.tool()
async def delete_scheduled_messages(entity: str, message_ids: list[int]) -> str:
    """Cancel scheduled messages in a chat before Telegram sends them.

    To change one instead, use `edit_scheduled_message`.

    Args:
        entity (`str`): The chat: ID, username, phone number, or "me".
        message_ids (`list[int]`): IDs from `get_scheduled_messages`.

    Returns:
        `str`: A success message if cancelled.
    """
    await tg.delete_scheduled_messages(parse_entity(entity), message_ids)
    return f"Scheduled messages {message_ids} cancelled in {entity}"


@mcp.tool()
async def edit_scheduled_message(
    entity: str,
    message_id: int,
    message: str | None = None,
    schedule: str | None = None,
) -> str:
    """Change the text, the send time, or both of a scheduled message.

    Args:
        entity (`str`): The chat: ID, username, phone number, or "me".
        message_id (`int`): ID from `get_scheduled_messages`.
        message (`str`, optional): New text, Markdown as in `send_message`.
            Without it the text is kept.
        schedule (`str`, optional): New send time, RFC 3339 with an offset, as
            in `send_message`. Without it the time is kept.

    Returns:
        `str`: The message ID and the send time Telegram now holds.
    """
    _schedule = parse_schedule(schedule) if schedule is not None else None
    edited = await tg.edit_scheduled_message(
        parse_entity(entity), message_id, message=message, schedule=_schedule
    )
    if edited is None or edited.date is None:
        return (
            f"Scheduled message {message_id} in {entity} edited, but it is no "
            "longer in the scheduled list: check get_scheduled_messages"
        )
    return (
        f"Scheduled message in {entity} edited: id {edited.message_id}, "
        f"sends at {edited.date.isoformat()}"
    )


@mcp.tool()
async def search_dialogs(
    query: str, limit: int = 10, global_search: bool = False
) -> list[Dialog]:
    """Search for users, groups, and channels.

    Retrieves users, groups, and channels and filters them based
    on the provided query. The query performs a case-insensitive search.

    !IMPORTANT: If the query doesn't return the correct results, it means that
    the query is not specific enough. Try to be more specific with the query or
    use a different query.

    Args:
        query (`str`): A query string to filter the dialogs.
            The search will return only dialogs where the query string is
            found within the dialog's title or username.

        limit (`int`, optional): The maximum number of dialogs to return.
            Defaults to 10. The limit must be greater than 0.

        global_search (`bool`, optional): Whether to perform a global search.
            Defaults to False.

    Returns:
        `list[Dialog]`: A list of dialogs that match the query if successful,
            or an error message if request failed.
    """

    return await tg.search_dialogs(query, limit, global_search)


@mcp.tool()
async def get_draft(entity: str) -> str:
    """Get the draft message for a specific entity.

    Finds the draft message for an entity specified by username, chat_id,
    phone number, or 'me'.

    !IMPORTANT: If the entity is not found, it will return an error message.
    If you are not sure about the entity, use the `search_dialogs`
    tool and ask the user to select the correct entity from the list.

    Args:
        entity (`str`):
            The identifier of the entity to get the draft message for.
            This can be a Telegram chat ID, a username, a phone number, or 'me'.

    Returns:
        `str`:
            The draft message (empty string if no draft) for the specific entity
            or an error message if request failed.
    """

    _entity = parse_entity(entity)

    return await tg.get_draft(_entity)


@mcp.tool()
async def set_draft(entity: str, message: str) -> str:
    """Set a draft message for a specific entity.

    Sets a draft message for an entity specified by username, chat_id,
    phone number, or 'me'.

    !IMPORTANT: If the entity is not found, it will return an error message.
    If you are not sure about the entity, use the `search_dialogs`
    tool and ask the user to select the correct entity from the list.

    Args:
        entity (`str`):
            The identifier of the entity to save the draft message for.
            This can be a Telegram chat ID, a username, a phone number, or 'me'.

        message (`str`):
            The message to save as a draft.

    Returns:
        `str`:
            A success message if saved, or an error message if failed.
    """

    _entity = parse_entity(entity)

    await tg.set_draft(_entity, message)

    return f"Draft saved for {_entity}"


@mcp.tool()
async def get_messages(
    entity: str,
    limit: int = 10,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    unread: bool = False,
    mark_as_read: bool = False,
) -> Messages:
    """Get messages from a specific entity.

    Retrieves messages from an entity specified by username, chat_id,
    phone number, or 'me'.

    !IMPORTANT: If the entity is not found, it will return an error message.
    If you are not sure about the entity, use the `search_dialogs`
    tool and ask the user to select the correct entity from the list.

    Args:
        entity (`str`):
            The identifier of the entity to get messages from.
            This can be a Telegram chat ID, a username, a phone number, or 'me'.

        limit (`int`, optional):
            The maximum number of messages to retrieve.
            Defaults to 10.

        start_date (`datetime`, optional):
            The start date of the messages to retrieve.

        end_date (`datetime`, optional):
            The end date of the messages to retrieve.

        unread (`bool`, optional):
            Whether to get only unread messages.
            Defaults to False.

        mark_as_read (`bool`, optional):
            Whether to mark the messages as read.
            Defaults to False.

    Returns:
        `Messages`:
            A list of messages from the entity and the dialog the messages
            belong to if successful, or an error message if request failed.
    """

    _entity = parse_entity(entity)

    return await tg.get_messages(
        _entity,
        limit,
        start_date,
        end_date,
        unread,
        mark_as_read,
    )


@mcp.tool()
async def media_download(
    entity: str, message_id: int, path: str | None = None
) -> DownloadedMedia:
    """Download media from a specific message to a unique local file.

    Retrieves media from an entity specified by username, chat_id,
    phone number, or 'me' and saves it to a local directory with a unique name.

    !IMPORTANT: If the entity is not found, it will return an error message.
    If you are not sure about the entity, use the `search_dialogs`
    tool and ask the user to select the correct entity from the list.

    Args:
        entity (`str`):
            The identifier of the entity where the message exists.
            This can be a Telegram chat ID, a username, a phone number, or 'me'.

        message_id (`int`):
            The ID of the message containing the media to download.

        path (`str`, optional):
            The path to save the downloaded media.
            Defaults to a Path corresponding to `XDG_STATE_HOME`.

    Returns:
        `DownloadedMedia`:
            An object containing the absolute path and media details
            of the downloaded file if successful or an error message.
    """
    _entity = parse_entity(entity)

    return await tg.download_media(_entity, message_id, path)


@mcp.tool()
async def message_from_link(link: str) -> Message:
    """Get a message from a link.

    Retrieves a message from a link.

    !IMPORTANT: If the link is not a valid Telegram message link, or the account
    is not authorized to access the message, it will return an error message.

    Args:
        link (`str`): The link to the message.

    Returns:
        `Message`: The message from the link if successful, or an error message.
    """

    return await tg.message_from_link(link)
