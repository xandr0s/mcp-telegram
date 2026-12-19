"""Telegram client wrapper."""

import asyncio
import itertools
import logging
import re

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from pydantic import SecretStr
from pydantic_settings import BaseSettings
from telethon import TelegramClient, hints, types, utils  # type: ignore
from telethon.errors import FloodWaitError, PhoneNotOccupiedError  # type: ignore
from telethon.tl import custom, functions, patched  # type: ignore
from xdg_base_dirs import xdg_state_home

from mcp_telegram.types import (
    Dialog,
    DownloadedMedia,
    Media,
    MemberTagResult,
    Message,
    Messages,
)
from mcp_telegram.utils import get_unique_filename, parse_telegram_url

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Settings for the Telegram client."""

    api_id: str
    api_hash: SecretStr
    telegram_proxy_host: str | None = None
    """SOCKS5 proxy host; without it the client connects directly."""
    telegram_proxy_port: int = 1080


class Telegram:
    """Wrapper around `telethon.TelegramClient` class."""

    def __init__(self):
        self._state_dir = xdg_state_home() / "mcp-telegram"
        self._state_dir.mkdir(parents=True, exist_ok=True)

        self._session_file = self._state_dir / "session"

        self._downloads_dir = self._state_dir / "downloads"
        self._downloads_dir.mkdir(parents=True, exist_ok=True)

        self._client: TelegramClient | None = None
        self._phone_lookup_lock = asyncio.Lock()

    @property
    def client(self) -> TelegramClient:
        if self._client is None:
            raise RuntimeError("Client not created!")
        return self._client

    @property
    def session_file(self) -> Path:
        return self._session_file

    def create_client(
        self, api_id: str | None = None, api_hash: str | None = None
    ) -> TelegramClient:
        """Create a Telegram client.

        If `api_id` and `api_hash` are not provided, the client
        will use the default values from the `Settings` class.

        Args:
            api_id (`int`, optional): The API ID for the Telegram client.
            api_hash (`str`, optional): The API hash for the Telegram client.

        Returns:
            `telethon.TelegramClient`: The created Telegram client.

        Raises:
            `pydantic_core.ValidationError`: If `api_id` and `api_hash`
            are not provided.
        """
        if self._client is not None:
            return self._client

        settings: Settings
        if api_id is None or api_hash is None:
            settings = Settings()  # type: ignore
        else:
            settings = Settings(api_id=api_id, api_hash=SecretStr(api_hash))

        connection: dict[str, Any] = {}
        if settings.telegram_proxy_host:
            connection["proxy"] = {
                "proxy_type": "socks5",
                "addr": settings.telegram_proxy_host,
                "port": settings.telegram_proxy_port,
            }

        self._client = TelegramClient(
            session=self._session_file,
            api_id=int(settings.api_id),
            api_hash=settings.api_hash.get_secret_value(),
            **connection,
        )

        return self._client

    async def list_chat_members(
        self, entity: str | int, offset: int = 0, limit: int = 200
    ) -> dict[str, Any]:
        """Read one supergroup membership page, including completeness metadata.

        Advance offset by returned_count, not by the requested limit. Compare
        unique user IDs with total and participants_count before claiming a full
        roster; Telegram may restrict visibility. No participants are modified.
        """
        if offset < 0 or not 1 <= limit <= 200:
            raise ValueError("offset must be non-negative and limit between 1 and 200")
        chat = await self.client.get_entity(entity)
        if not isinstance(chat, types.Channel) or not chat.megagroup:
            raise ValueError("Member listing requires a supergroup")
        full = await self.client(functions.channels.GetFullChannelRequest(chat))
        page = await self.client(
            functions.channels.GetParticipantsRequest(
                channel=chat,
                filter=types.ChannelParticipantsSearch(""),
                offset=offset,
                limit=limit,
                hash=0,
            )
        )
        users = {user.id: user for user in page.users}
        members = []
        for participant in page.participants:
            user = users[participant.user_id]
            members.append(
                {
                    "id": user.id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "username": user.username,
                    "usernames": [
                        alias.username
                        for alias in (user.usernames or [])
                        if alias.active
                    ],
                    "phone": user.phone,
                    "bot": bool(user.bot),
                    "deleted": bool(user.deleted),
                    "tag": getattr(participant, "rank", None),
                }
            )
        return {
            "chat_id": utils.get_peer_id(chat),
            "title": chat.title,
            "offset": offset,
            "returned_count": len(page.participants),
            "total": page.count,
            "participants_count": full.full_chat.participants_count,
            "participants_hidden": bool(full.full_chat.participants_hidden),
            "can_view_participants": bool(full.full_chat.can_view_participants),
            "members": members,
        }

    async def resolve_phone(self, phone: str) -> dict[str, Any]:
        """Resolve a phone number without importing or mutating contacts."""
        if not isinstance(phone, str) or not re.fullmatch(r"\+\d{10,15}", phone):
            raise ValueError(
                "phone must be in international +digits format (10..15 digits)"
            )

        request = functions.contacts.ResolvePhoneRequest(phone=phone)
        async with self._phone_lookup_lock:
            try:
                response = await self.client(request, flood_sleep_threshold=0)
            except PhoneNotOccupiedError:
                return {"status": "not_found"}
            except FloodWaitError as error:
                return {"status": "rate_limited", "retry_after": error.seconds}
            finally:
                await asyncio.sleep(3)

        user_id = response.peer.user_id
        user = next(
            (candidate for candidate in response.users if candidate.id == user_id), None
        )
        if not isinstance(user, types.User):
            return {"status": "not_found"}
        return {
            "status": "found",
            "id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "username": user.username,
            "usernames": [
                alias.username for alias in (user.usernames or []) if alias.active
            ],
            "deleted": bool(user.deleted),
            "bot": bool(user.bot),
        }

    @staticmethod
    def _title(title: str) -> str:
        title = title.strip()
        if not 1 <= len(title) <= 128:
            raise ValueError("Title must contain 1..128 characters")
        return title

    async def _forum(
        self, chat_id: int
    ) -> tuple[types.Channel, types.InputPeerChannel]:
        chat = await self.client.get_entity(chat_id)
        if not (
            isinstance(chat, types.Channel)
            and chat.megagroup
            and chat.forum
            and chat.access_hash is not None
            and await self.client.get_peer_id(chat) == chat_id
        ):
            raise ValueError("Expected the marked ID of a forum supergroup")
        return chat, types.InputPeerChannel(chat.id, chat.access_hash)

    async def create_forum(self, title: str, dry_run: bool = True) -> dict[str, Any]:
        """Create a private forum and return its marked ID."""
        title = self._title(title)
        if dry_run:
            return {"title": title, "applied": False}
        result = cast(
            types.Updates | types.UpdatesCombined,
            await self.client(
                functions.channels.CreateChannelRequest(
                    title=title, about="", megagroup=True, forum=True
                )
            ),
        )
        for chat in result.chats:
            if isinstance(chat, types.Channel) and chat.megagroup and chat.forum:
                return {
                    "title": chat.title,
                    "chat_id": await self.client.get_peer_id(chat),
                    "applied": True,
                }
        raise RuntimeError("Creation uncertain; check search_dialogs before retrying")

    async def list_forum_topics(
        self,
        chat_id: int,
        offset_topic: int,
        offset_id: int,
        offset_date: datetime | None,
    ) -> dict[str, Any]:
        """Return topic IDs and the Telegram pagination cursor."""
        _, peer = await self._forum(chat_id)
        page = cast(
            types.messages.ForumTopics,
            await self.client(
                functions.messages.GetForumTopicsRequest(
                    peer=peer,
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_topic=offset_topic,
                    limit=100,
                )
            ),
        )
        topics = [t for t in page.topics if isinstance(t, types.ForumTopic)]
        cursor = None
        if topics:
            last = topics[-1]
            date = last.date
            if not page.order_by_create_date:
                date = next(
                    (
                        m.date
                        for m in page.messages
                        if m.id == last.top_message
                        and not isinstance(m, types.MessageEmpty)
                    ),
                    last.date,
                )
            cursor = {
                "offset_topic": last.id,
                "offset_id": last.top_message,
                "offset_date": date,
            }
        return {
            "chat_id": chat_id,
            "topics": [{"topic_id": t.id, "title": t.title} for t in topics],
            "next": cursor,
        }

    async def create_forum_topic(
        self, chat_id: int, title: str, dry_run: bool = True
    ) -> dict[str, Any]:
        """Return the service message ID, not the latest reply ID."""
        title = self._title(title)
        chat, peer = await self._forum(chat_id)
        preview = {"chat_id": chat_id, "chat": chat.title, "title": title}
        if dry_run:
            return {**preview, "applied": False}
        result = cast(
            types.Updates | types.UpdatesCombined,
            await self.client(
                functions.messages.CreateForumTopicRequest(peer=peer, title=title)
            ),
        )
        for update in result.updates:
            message = getattr(update, "message", None)
            action = getattr(message, "action", None)
            if (
                message is not None
                and isinstance(action, types.MessageActionTopicCreate)
                and action.title == title
                and message.peer_id == types.PeerChannel(chat.id)
            ):
                return {**preview, "topic_id": message.id, "applied": True}
        raise RuntimeError("Creation uncertain; list topics before retrying")

    async def invite_forum_bot(
        self, chat_id: int, bot: str | int, dry_run: bool = True
    ) -> dict[str, Any]:
        """Resolve a bot or invite it as a regular member."""
        if not dry_run and not isinstance(bot, int):
            raise ValueError("Apply using the numeric bot ID from preview")
        chat, peer = await self._forum(chat_id)
        user = await self.client.get_entity(bot)
        if not isinstance(user, types.User) or not user.bot or user.deleted:
            raise ValueError("Expected an active Telegram bot")
        if not dry_run:
            if user.access_hash is None:
                raise ValueError("Cannot invite an incomplete bot profile")
            result = cast(
                types.messages.InvitedUsers,
                await self.client(
                    functions.channels.InviteToChannelRequest(
                        channel=types.InputChannel(peer.channel_id, peer.access_hash),
                        users=[types.InputUser(user.id, user.access_hash)],
                    )
                ),
            )
            if result.missing_invitees:
                raise RuntimeError("Telegram did not add the bot")
        return {
            "chat_id": chat_id,
            "chat": chat.title,
            "bot_id": user.id,
            "username": user.username,
            "applied": not dry_run,
        }

    async def set_topic_notifications(
        self, chat_id: int, topic_id: int, mode: str, dry_run: bool = True
    ) -> dict[str, Any]:
        """Change only this account's notification settings for one topic."""
        if mode not in ("default", "silent", "mute") or topic_id <= 0:
            raise ValueError("Invalid mode or topic ID")
        chat, peer = await self._forum(chat_id)
        page = cast(
            types.messages.ForumTopics,
            await self.client(
                functions.messages.GetForumTopicsByIDRequest(
                    peer=peer, topics=[topic_id]
                )
            ),
        )
        topic = next(
            (
                t
                for t in page.topics
                if isinstance(t, types.ForumTopic) and t.id == topic_id
            ),
            None,
        )
        if topic is None:
            raise ValueError("Topic not found in forum")
        if not dry_run:
            settings = types.InputPeerNotifySettings(
                mute_until=datetime.fromtimestamp(
                    2147483647 if mode == "mute" else 0, timezone.utc
                ),
                sound=types.NotificationSoundNone()
                if mode == "silent"
                else types.NotificationSoundDefault(),
            )
            ok = cast(
                bool,
                await self.client(
                    functions.account.UpdateNotifySettingsRequest(
                        peer=types.InputNotifyForumTopic(
                            peer=peer, top_msg_id=topic_id
                        ),
                        settings=settings,
                    )
                ),
            )
            if not ok:
                raise RuntimeError("Telegram rejected notification settings")
        return {
            "chat_id": chat_id,
            "chat": chat.title,
            "topic_id": topic_id,
            "title": topic.title,
            "mode": mode,
            "applied": not dry_run,
        }

    async def set_member_tag(
        self,
        entity: str | int,
        member: str | int,
        tag: str,
        dry_run: bool = True,
    ) -> MemberTagResult:
        """Resolve or apply a group member tag using the existing connection.

        Args:
            entity: Basic group or supergroup identifier.
            member: User identifier.
            tag: Up to 16 characters, or empty to remove the tag.
            dry_run: Resolve identities without writing when true. Membership,
                permissions and Telegram's emoji restriction are checked by
                Telegram on application, not guaranteed by the preview.

        Returns:
            Resolved numeric IDs, tag and whether the write succeeded.

        Raises:
            ValueError: Tag too long, unsupported chat or non-user participant.
            RPCError: Telegram rejects resolution or the tag update.
        """
        if len(tag) > 16:
            raise ValueError("Member tags must be at most 16 characters")

        chat = await self.client.get_entity(entity)
        if not (
            isinstance(chat, types.Chat)
            or (isinstance(chat, types.Channel) and chat.megagroup)
        ):
            raise ValueError("Member tags require a basic group or supergroup")

        user = await self.client.get_entity(member)
        if not isinstance(user, types.User):
            raise ValueError("The member must be a Telegram user")

        peer = await self.client.get_input_entity(chat)
        participant = await self.client.get_input_entity(user)
        if not dry_run:
            await self.client(
                functions.messages.EditChatParticipantRankRequest(
                    peer=peer, participant=participant, rank=tag
                )
            )

        return MemberTagResult(
            chat_id=utils.get_peer_id(chat),
            user_id=user.id,
            tag=tag,
            applied=not dry_run,
        )

    async def send_message(
        self,
        entity: str | int,
        message: str = "",
        file_path: list[str] | None = None,
        reply_to: int | None = None,
        schedule: datetime | None = None,
    ) -> list[Message]:
        """Send a message to a Telegram user, group, or channel.

        Args:
            entity (`str | int`): The recipient of the message.
            message (`str`, optional): The message to send.
            file_path (`list[str]`, optional): The list of paths to the files
                to be sent.
            reply_to (`int`, optional): The message ID to reply to.
            schedule (`datetime`, optional): Send time; the message waits in the
                chat's scheduled list until then. Without it, sends now.

        Returns:
            `list[Message]`: The sent or scheduled messages (several for an
                album); a scheduled message's `date` is its send time. Empty if
                Telegram did not echo the message back.

        Raises:
            `FileNotFoundError`: If a file does not exist or is not a file.
        """

        if file_path:
            for path in file_path:
                _path = Path(path)
                if not _path.exists() or not _path.is_file():
                    logger.error(f"File {path} does not exist or is not a file.")
                    raise FileNotFoundError(
                        f"File {path} does not exist or is not a file."
                    )

        sent = await self.client.send_message(
            entity,
            message,
            file=file_path,  # type: ignore
            reply_to=reply_to,  # type: ignore
            schedule=schedule,  # type: ignore
        )
        sent_list = sent if isinstance(sent, list) else [sent]  # type: ignore
        return [
            Message.from_message(m)  # type: ignore
            for m in sent_list  # type: ignore
            if m is not None
        ]

    async def edit_message(
        self, entity: str | int, message_id: int, message: str
    ) -> None:
        """Edit a message from a specific entity.

        Args:
            entity (`str | int`): The identifier of the entity.
            message_id (`int`): The ID of the message to edit.
            message (`str`): The message to edit the message to.
        """
        await self.client.edit_message(entity, message_id, message)

    async def delete_message(self, entity: str | int, message_ids: list[int]) -> None:
        """Delete a message from a specific entity.

        Args:
            entity (`str | int`): The identifier of the entity.
            message_ids (`list[int]`): The IDs of the messages to delete.
        """
        await self.client.delete_messages(entity, message_ids)

    async def get_scheduled_messages(self, entity: str | int) -> list[Message]:
        """List the messages scheduled in a chat, soonest first.

        Args:
            entity (`str | int`): The chat.

        Returns:
            `list[Message]`: Scheduled messages; `date` is the send time.
        """
        unsent = datetime.min.replace(tzinfo=timezone.utc)
        results: list[Message] = []
        async for message in self.client.iter_messages(  # type: ignore
            entity, scheduled=True
        ):
            if isinstance(message, patched.Message):
                results.append(Message.from_message(message))
        return sorted(results, key=lambda m: m.date or unsent)

    async def delete_scheduled_messages(
        self, entity: str | int, message_ids: list[int]
    ) -> None:
        """Cancel scheduled messages before Telegram sends them.

        Args:
            entity (`str | int`): The chat.
            message_ids (`list[int]`): IDs from `get_scheduled_messages`.
        """
        peer = await self.client.get_input_entity(entity)
        await self.client(
            functions.messages.DeleteScheduledMessagesRequest(peer=peer, id=message_ids)
        )

    async def edit_scheduled_message(
        self,
        entity: str | int,
        message_id: int,
        message: str | None = None,
        schedule: datetime | None = None,
    ) -> Message | None:
        """Change the text, the send time, or both of a scheduled message.

        Args:
            entity (`str | int`): The chat.
            message_id (`int`): ID from `get_scheduled_messages`.
            message (`str`, optional): New text; without it the text is kept.
            schedule (`datetime`, optional): New send time; without it the
                time is kept.

        Returns:
            `Message | None`: The message as now scheduled, or None if it is no
                longer in the scheduled list.

        Raises:
            `ValueError`: Nothing to change, or no such scheduled message.
        """
        if message is None and schedule is None:
            raise ValueError("Nothing to change: pass message, schedule or both")
        current = await self._scheduled_message(entity, message_id)
        if current is None:
            raise ValueError(f"No scheduled message {message_id} in {entity}")
        # Telegram addresses a scheduled message by its ID together with
        # schedule_date, so it is always sent: the current time keeps it.
        when = schedule or current.date
        if message is None:
            # Only the time: leave text and formatting out of the request.
            peer = await self.client.get_input_entity(entity)
            await self.client(
                functions.messages.EditMessageRequest(
                    peer=peer, id=message_id, schedule_date=when
                )
            )
        else:
            await self.client.edit_message(entity, message_id, message, schedule=when)
        return await self._scheduled_message(entity, message_id)

    async def _scheduled_message(
        self, entity: str | int, message_id: int
    ) -> Message | None:
        return next(
            (
                m
                for m in await self.get_scheduled_messages(entity)
                if m.message_id == message_id
            ),
            None,
        )

    async def get_draft(self, entity: str | int) -> str:
        """Get the draft message from a specific entity.

        Args:
            entity (`str | int`): The identifier of the entity.

        Returns:
            `str`: The draft message from the specific entity.
        """
        draft = await self.client.get_drafts(entity)

        assert isinstance(draft, custom.Draft)

        if isinstance(draft.text, str):  # type: ignore
            return draft.text

        return ""

    async def set_draft(self, entity: str | int, message: str) -> None:
        """Set a draft message for a specific entity.

        Args:
            entity (`str | int`): The identifier of the entity.
            message (`str`): The message to save as a draft.
        """

        peer_id = await self.client.get_peer_id(entity)
        draft = await self.client.get_drafts(peer_id)

        assert isinstance(draft, custom.Draft)

        await draft.set_message(message)  # type: ignore

    async def get_messages(
        self,
        entity: str | int,
        limit: int = 20,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        unread: bool = False,
        mark_as_read: bool = False,
    ) -> Messages:
        """Get messages from a specific entity.

        Args:
            entity (`str | int`):
                The entity to get messages from.
            limit (`int`, optional):
                The maximum number of messages to get. Defaults to 20.
            start_date (`datetime`, optional):
                The start date of the messages to get.
            end_date (`datetime`, optional):
                The end date of the messages to get.
            unread (`bool`, optional):
                Whether to get only unread messages. Defaults to False.
            mark_as_read (`bool`, optional):
                Whether to mark the messages as read. Defaults to False.

        Returns:
            `list[Message]`:
                A list of messages from the specific entity, ordered newest to oldest.
        """

        if end_date is None:
            end_date = datetime.now(timezone.utc)

        # make it very old if start_date is not provided
        if start_date is None:
            start_date = end_date - timedelta(days=10000)

        # make sure the dates are timezone-aware
        if start_date.tzinfo is None:
            start_date = start_date.replace(tzinfo=timezone.utc)
        if end_date.tzinfo is None:
            end_date = end_date.replace(tzinfo=timezone.utc)

        _entity = await self.client.get_entity(entity)
        assert isinstance(_entity, hints.Entity)
        dialog = Dialog.from_entity(_entity, await self._can_send_message(_entity))

        if unread:
            if not dialog or dialog.unread_messages_count == 0:
                return Messages(messages=[], dialog=dialog)
            limit = min(limit, dialog.unread_messages_count)

        results: list[Message] = []
        async for message in self.client.iter_messages(  # type: ignore
            _entity,
            offset_date=end_date,  # fetching messages older than end_date
        ):
            # Skip service messages and empty messages immediately
            if not isinstance(message, patched.Message) or isinstance(
                message, patched.MessageService | patched.MessageEmpty
            ):
                continue

            if message.date is None:
                continue

            if message.date < start_date or len(results) >= limit:
                break

            if mark_as_read:
                try:
                    await message.mark_read()
                except Exception as e:
                    logger.warning(f"Failed to mark message {message.id} as read: {e}")

            await self._resolve_rich_message(_entity, message)
            results.append(Message.from_message(message))

        return Messages(messages=results, dialog=dialog)

    async def _resolve_rich_message(self, entity: hints.Entity, message: Any) -> None:
        """Replace a partial rich message with the full one, in place.

        Rich messages arrive alongside the message with `part=True`: that is the
        "read more" preview, not the post. On a real post the preview held 55
        blocks and 20 photos against 64 and 23 in the full version, so ~600
        characters of text and three photos were missing. `messages.getRichMessage`
        returns the whole thing.
        """
        rich = getattr(message, "rich_message", None)
        if rich is None or not getattr(rich, "part", False):
            return
        try:
            result = await self.client(  # type: ignore
                functions.messages.GetRichMessageRequest(peer=entity, id=message.id)
            )
        except Exception as e:
            logger.warning(f"Failed to fetch full rich message {message.id}: {e}")
            return
        for full in getattr(result, "messages", None) or []:
            if full.id == message.id and getattr(full, "rich_message", None):
                message.rich_message = full.rich_message
                return

    async def download_media(
        self, entity: str | int, message_id: int, path: str | None = None
    ) -> DownloadedMedia:
        """Download media attached to a specific message to a unique local file.

        Args:
            entity (`str | int`): The chat/user where the message exists.
            message_id (`int`): The ID of the message containing the media.

        Returns:
            `DownloadedMedia`: An object containing the absolute path
                             and media details of the downloaded file.
        """

        # Fetch the specific message
        message = await self.client.get_messages(entity, ids=message_id)  # type: ignore

        if not message or not isinstance(message, patched.Message):
            raise ValueError(
                f"Message {message_id} not found or invalid in entity {entity}."
            )

        media = Media.from_message(message)
        if not media:
            raise ValueError(
                f"Message {message_id} in entity {entity} does not contain \
                    downloadable media."
            )

        filename = get_unique_filename(message)
        if path:
            filepath = Path(path) / filename
        else:
            filepath = self._downloads_dir / filename

        # Attempt to download the media to the specified file path
        try:
            downloaded_path = await message.download_media(file=filepath)  # type: ignore
        except Exception as e:
            logger.error(
                f"Error during media download for message {message_id} "
                f"in entity {entity}: {e}",
                exc_info=True,
            )
            raise e

        if downloaded_path and isinstance(downloaded_path, str):
            absolute_path = str(Path(downloaded_path).resolve())
            logger.info(
                f"Successfully downloaded media for message {message_id} \
                    to {absolute_path}."
            )
            return DownloadedMedia(path=absolute_path, media=media)

        raise ValueError(
            f"Failed to download media for message {message_id}. "
            f"download_media returned: {downloaded_path}"
        )

    async def message_from_link(self, link: str) -> Message:
        """Get a message from a link.

        Args:
            link (`str`): The link to get the message from.

        Returns:
            `Message`: The message from the link.

        Raises:
            `ValueError`: If the link is not a valid Telegram link.
        """

        # Parse the link to get the entity and message ID
        parsed_result = parse_telegram_url(link)

        if parsed_result is None:
            raise ValueError(
                f"Could not parse valid entity/message ID from link: {link}"
            )

        entity, message_id = parsed_result

        # Fetch the specific message using the parsed entity and ID
        message = await self.client.get_messages(entity, ids=message_id)  # type: ignore

        if not message or not isinstance(message, patched.Message):
            raise ValueError(
                f"Could not retrieve message {message_id} from entity {entity} \
                    (parsed from link: {link})"
            )

        await self._resolve_rich_message(entity, message)
        return Message.from_message(message)

    async def _can_send_message(self, entity: hints.Entity) -> bool:
        """Check if the logged-in account can send messages to an entity.

        Args:
            entity (`hints.Entity`): The entity to check.

        Returns:
            `bool`: Whether the account can send messages to the entity.
        """

        if isinstance(entity, types.User):
            return True
        else:
            try:
                permissions = await self.client.get_permissions(entity, "me")
                assert isinstance(permissions, custom.ParticipantPermissions)

                if permissions.is_creator or (
                    permissions.is_admin and permissions.post_messages
                ):
                    return True

                if isinstance(entity, types.Channel) and entity.broadcast:
                    return False  # Regular members can't send to broadcast channels

                if permissions.is_banned:
                    assert isinstance(
                        permissions.participant,  # type: ignore
                        types.ChannelParticipantBanned,
                    )
                    return not permissions.participant.banned_rights.send_messages

                banned_rights = await self.client.get_permissions(entity)
                assert isinstance(banned_rights, types.ChatBannedRights)

                return not banned_rights.send_messages

            except Exception as e:
                logger.warning(f"Failed to get permissions for entity {entity}: {e}")
                return False

    async def search_dialogs(
        self, query: str, limit: int, global_search: bool = False
    ) -> list[Dialog]:
        """Search for users, groups, and channels globally.

        Args:
            query (`str`): The search query.
            limit (`int`): Maximum number of results to return.
            global_search (`bool`, optional): Whether to search globally.
                Defaults to False.

        Returns:
            `list[Dialog]`: A list of Dialog objects representing the search results.

        Raises:
            `ValueError`: If the query is empty or the limit is not greater than 0.
        """
        if not query:
            raise ValueError("Query cannot be empty!")

        if limit <= 0:
            raise ValueError("Limit must be greater than 0!")

        response: Any = await self.client(
            functions.contacts.SearchRequest(
                q=query,
                limit=limit,
            )
        )

        assert isinstance(response, types.contacts.Found)

        priority: dict[int, int] = {}
        for i, peer in enumerate(
            itertools.chain(response.my_results, response.results)
            if global_search
            else response.my_results
        ):
            peer_id = await self.client.get_peer_id(peer)
            priority[peer_id] = i

        result: list[Dialog] = []
        for x in itertools.chain(response.users, response.chats):
            if isinstance(x, hints.Entity):
                peer_id = await self.client.get_peer_id(x)
                if peer_id in priority:
                    can_send_message = await self._can_send_message(x)
                    try:
                        dialog = Dialog.from_entity(x, can_send_message)
                        result.append(dialog)
                    except Exception as e:
                        logger.warning(f"Failed to get dialog for entity {x.id}: {e}")

        # Sort results based on priority
        result.sort(key=lambda x: priority.get(x.id))  # type: ignore

        return result
