from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx
from telethon import TelegramClient, errors, events
from telethon.tl import functions, types

from .types import TelegramBotConfig
from .utils import (
    TelegramMessageLink,
    build_httpx_proxy,
    build_string_session,
    build_telethon_proxy,
    sanitize_filename,
)

logger = logging.getLogger(__name__)

BOT_API_MAX_FILE_BYTES = 20 * 1024 * 1024
MTPROTO_CHUNK_SIZE = 512 * 1024
BOT_SESSION_DIR = Path("data/telegram_bot")


@dataclass
class IncomingMedia:
    filename: str
    size: int | None
    mime_type: str | None
    kind: str  # document, video, photo, audio, voice, animation, sticker
    # Transport-specific handle used by open_media_stream
    raw: Any


@dataclass
class IncomingMessage:
    chat_id: str
    message_id: int
    sender_id: str | None
    sender_username: str | None
    is_private: bool
    text: str
    media: IncomingMedia | None = None


BotCommandsSpec = [
    ("start", "Start Foxel Telegram Bot"),
    ("help", "Show all commands and usage"),
    ("dir", "View or change Foxel target directory"),
    ("ls", "Browse Foxel directories"),
    ("url", "Transfer a file from an HTTP(S) URL"),
    ("links", "Batch transfer consecutive t.me message links"),
    ("autodelete", "Toggle auto-deleting original messages"),
    ("status", "Show active transfer tasks"),
    ("cancel", "Cancel an active transfer task"),
    ("version", "Show Foxel version and bot mode"),
]


class BaseBotTransport:
    mode: str = "none"

    def __init__(
        self,
        config: TelegramBotConfig,
        *,
        on_message: Callable[[IncomingMessage], Awaitable[None]],
        on_messages_deleted: Callable[[str | None, list[int]], Awaitable[None]],
        on_fatal_error: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.on_message = on_message
        self.on_messages_deleted = on_messages_deleted
        self.on_fatal_error = on_fatal_error
        self.bot_username: str | None = None
        self.bot_id: int | None = None
        self.user_client_connected: bool = False
        self.user_username: str | None = None

    async def start(self) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        raise NotImplementedError

    async def send_message(self, chat_id: str, text: str, *, reply_to: int | None = None) -> int | None:
        raise NotImplementedError

    async def edit_message(self, chat_id: str, message_id: int, text: str) -> None:
        raise NotImplementedError

    async def delete_messages(self, chat_id: str, message_ids: list[int]) -> None:
        raise NotImplementedError

    def open_media_stream(self, media: IncomingMedia) -> AsyncIterator[bytes]:
        raise NotImplementedError

    async def read_small_media_bytes(self, media: IncomingMedia, max_bytes: int = 256 * 1024) -> bytes:
        buf = bytearray()
        async for chunk in self.open_media_stream(media):
            if chunk:
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"Batch script exceeds maximum size ({max_bytes} bytes)")
        return bytes(buf)

    async def fetch_link_media(self, link: TelegramMessageLink) -> IncomingMedia:
        raise ValueError(
            "Transferring from Telegram message links requires MTProto mode (configure API ID and API Hash in System Settings)."
        )


def _extract_telethon_media(message: Any, *, source_client: TelegramClient) -> IncomingMedia | None:
    if not message or not getattr(message, "media", None):
        return None
    if isinstance(message.media, (types.MessageMediaWebPage, types.MessageMediaEmpty)):
        return None

    doc = getattr(message, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", None)
        size = getattr(doc, "size", None)
        file_name = None
        kind = "document"
        for attr in getattr(doc, "attributes", None) or []:
            if isinstance(attr, types.DocumentAttributeFilename):
                file_name = attr.file_name
            elif isinstance(attr, types.DocumentAttributeVideo):
                kind = "video"
            elif isinstance(attr, types.DocumentAttributeAudio):
                kind = "voice" if getattr(attr, "voice", False) else "audio"
            elif isinstance(attr, types.DocumentAttributeAnimated):
                kind = "animation"
            elif isinstance(attr, types.DocumentAttributeSticker):
                kind = "sticker"
        fallback_stem = f"{kind}_{getattr(doc, 'id', getattr(message, 'id', 'file'))}"
        filename = sanitize_filename(file_name, fallback_stem=fallback_stem, mime_type=mime)
        return IncomingMedia(
            filename=filename,
            size=int(size) if size is not None else None,
            mime_type=mime,
            kind=kind,
            raw=(source_client, message),
        )

    photo = getattr(message, "photo", None)
    if photo is not None:
        size = None
        sizes = getattr(photo, "sizes", None) or []
        for s in reversed(sizes):
            if isinstance(s, types.PhotoSizeProgressive) and getattr(s, "sizes", None):
                size = max(s.sizes)
                break
            if isinstance(s, types.PhotoSize) and getattr(s, "size", None):
                size = s.size
                break
        filename = sanitize_filename(None, fallback_stem=f"photo_{getattr(photo, 'id', message.id)}", default_ext=".jpg")
        return IncomingMedia(
            filename=filename,
            size=int(size) if size is not None else None,
            mime_type="image/jpeg",
            kind="photo",
            raw=(source_client, message),
        )

    return None


class MTProtoBotTransport(BaseBotTransport):
    mode = "mtproto"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._bot_client: TelegramClient | None = None
        self._user_client: TelegramClient | None = None
        self._runner_task: asyncio.Task | None = None
        self._stopping = False

    def _bot_session_path(self) -> str:
        BOT_SESSION_DIR.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{self.config.api_id}:{self.config.bot_token}".encode("utf-8")).hexdigest()[:16]
        return str(BOT_SESSION_DIR / f"bot_{digest}")

    async def start(self) -> None:
        if not (self.config.api_id and self.config.api_hash and self.config.bot_token):
            raise ValueError("MTProto mode requires api_id, api_hash, and bot_token")

        self._stopping = False
        proxy = build_telethon_proxy(self.config)
        self._bot_client = TelegramClient(
            self._bot_session_path(),
            int(self.config.api_id),
            self.config.api_hash,
            proxy=proxy,
        )
        await self._bot_client.start(bot_token=self.config.bot_token)
        me = await self._bot_client.get_me()
        self.bot_id = int(me.id) if me else None
        self.bot_username = getattr(me, "username", None)

        if self.config.user_session_string:
            try:
                user_session = build_string_session(self.config.user_session_string)
                self._user_client = TelegramClient(
                    user_session,
                    int(self.config.api_id),
                    self.config.api_hash,
                    proxy=proxy,
                )
                await self._user_client.connect()
                if await self._user_client.is_user_authorized():
                    user_me = await self._user_client.get_me()
                    self.user_client_connected = True
                    self.user_username = getattr(user_me, "username", None) or str(getattr(user_me, "id", ""))
                else:
                    logger.warning("Telegram user_session_string is not authorized; restricted link transfer disabled.")
                    await self._user_client.disconnect()
                    self._user_client = None
            except Exception as exc:
                logger.warning("Failed to connect Telegram user session client: %s", type(exc).__name__)
                if self._user_client:
                    try:
                        await self._user_client.disconnect()
                    except Exception:
                        pass
                self._user_client = None

        try:
            await self._bot_client(
                functions.bots.SetBotCommandsRequest(
                    scope=types.BotCommandScopeDefault(),
                    lang_code="",
                    commands=[types.BotCommand(command=cmd, description=desc) for cmd, desc in BOT_COMMANDS_SPEC],
                )
            )
        except Exception:
            logger.debug("Failed to register Telegram bot commands", exc_info=True)

        @self._bot_client.on(events.NewMessage())
        async def _handle_new_message(event: events.NewMessage.Event) -> None:
            if event.out:
                return
            sender = await event.get_sender()
            sender_id = str(getattr(sender, "id", "")) if sender is not None else (
                str(event.sender_id) if event.sender_id is not None else None
            )
            sender_username = getattr(sender, "username", None) if sender is not None else None
            chat_id = str(event.chat_id)
            media = _extract_telethon_media(event.message, source_client=self._bot_client)
            incoming = IncomingMessage(
                chat_id=chat_id,
                message_id=int(event.id),
                sender_id=sender_id,
                sender_username=sender_username,
                is_private=bool(event.is_private),
                text=(event.raw_text or "").strip(),
                media=media,
            )
            asyncio.create_task(self._dispatch_message(incoming))

        @self._bot_client.on(events.MessageDeleted())
        async def _handle_deleted(event: events.MessageDeleted.Event) -> None:
            chat_id = str(event.chat_id) if event.chat_id is not None else None
            deleted_ids = [int(mid) for mid in (event.deleted_ids or [])]
            if deleted_ids:
                asyncio.create_task(self.on_messages_deleted(chat_id, deleted_ids))

        self._runner_task = asyncio.create_task(self._watch_disconnect())

    async def _dispatch_message(self, incoming: IncomingMessage) -> None:
        try:
            await self.on_message(incoming)
        except Exception:
            logger.exception("Error while handling MTProto Telegram message")

    async def _watch_disconnect(self) -> None:
        if not self._bot_client:
            return
        try:
            await self._bot_client.run_until_disconnected()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._stopping:
                logger.error("MTProto bot disconnected unexpectedly: %s", type(exc).__name__)
                if self.on_fatal_error:
                    self.on_fatal_error(str(exc) or type(exc).__name__)

    async def stop(self) -> None:
        self._stopping = True
        if self._bot_client:
            try:
                await self._bot_client.disconnect()
            except Exception:
                pass
        if self._user_client:
            try:
                await self._user_client.disconnect()
            except Exception:
                pass
        if self._runner_task and not self._runner_task.done():
            self._runner_task.cancel()
            await asyncio.gather(self._runner_task, return_exceptions=True)
        self._bot_client = None
        self._user_client = None
        self._runner_task = None
        self.user_client_connected = False
        self.user_username = None

    async def send_message(self, chat_id: str, text: str, *, reply_to: int | None = None) -> int | None:
        if not self._bot_client:
            return None
        peer = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        msg = await self._bot_client.send_message(peer, text, reply_to=reply_to, link_preview=False)
        return int(msg.id) if msg else None

    async def edit_message(self, chat_id: str, message_id: int, text: str) -> None:
        if not self._bot_client:
            return
        peer = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        try:
            await self._bot_client.edit_message(peer, message_id, text, link_preview=False)
        except errors.MessageNotModifiedError:
            return
        except errors.FloodWaitError:
            return
        except Exception:
            logger.debug("Ignoring Telegram edit_message error", exc_info=True)

    async def delete_messages(self, chat_id: str, message_ids: list[int]) -> None:
        if not self._bot_client or not message_ids:
            return
        peer = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        try:
            await self._bot_client.delete_messages(peer, message_ids)
        except Exception:
            logger.debug("Failed to delete Telegram messages", exc_info=True)

    async def open_media_stream(self, media: IncomingMedia) -> AsyncIterator[bytes]:
        client, message = media.raw
        if not client or not client.is_connected():
            raise RuntimeError("Telegram client is not connected")
        async for chunk in client.iter_download(message.media, request_size=MTPROTO_CHUNK_SIZE):
            if chunk:
                yield bytes(chunk)

    async def fetch_link_media(self, link: TelegramMessageLink) -> IncomingMedia:
        clients_to_try: list[TelegramClient] = []
        if self._user_client and self._user_client.is_connected():
            clients_to_try.append(self._user_client)
        if self._bot_client and self._bot_client.is_connected():
            clients_to_try.append(self._bot_client)

        last_err: Exception | None = None
        for client in clients_to_try:
            try:
                peer = link.peer_id
                message = await client.get_messages(peer, ids=link.message_id)
                if not message:
                    last_err = ValueError("Message not found")
                    continue
                media = _extract_telethon_media(message, source_client=client)
                if not media:
                    raise ValueError("The linked Telegram message does not contain downloadable media")
                return media
            except ValueError:
                raise
            except Exception as exc:
                last_err = exc
                continue

        if not self._user_client:
            raise ValueError(
                "Could not fetch this Telegram link. For private or restricted channels/groups, configure User Session String in Foxel System Settings."
            )
        raise ValueError(f"Failed to fetch message from Telegram link: {last_err}")


BOT_COMMANDS_SPEC = BotCommandsSpec


class BotApiPollingTransport(BaseBotTransport):
    mode = "bot_api"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._client: httpx.AsyncClient | None = None
        self._poll_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._offset: int = 0

    @property
    def _base_url(self) -> str:
        return f"https://api.telegram.org/bot{self.config.bot_token}"

    @property
    def _file_base_url(self) -> str:
        return f"https://api.telegram.org/file/bot{self.config.bot_token}"

    async def _api_call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        if not self._client:
            raise RuntimeError("Bot API HTTP client is not initialized")
        resp = await self._client.post(
            f"{self._base_url}/{method}",
            json=payload or {},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            desc = data.get("description") or f"Telegram API {method} failed"
            raise RuntimeError(desc)
        return data.get("result")

    async def start(self) -> None:
        if not self.config.bot_token:
            raise ValueError("bot_token is required")
        self._stop_event.clear()
        proxy_url = build_httpx_proxy(self.config)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0),
            proxy=proxy_url,
            trust_env=False,
        )
        try:
            me = await self._api_call("getMe", timeout=15.0)
            self.bot_id = int(me["id"]) if me and "id" in me else None
            self.bot_username = me.get("username") if isinstance(me, dict) else None

            try:
                await self._api_call(
                    "setMyCommands",
                    {"commands": [{"command": cmd, "description": desc} for cmd, desc in BOT_COMMANDS_SPEC]},
                    timeout=15.0,
                )
            except Exception:
                logger.debug("Failed to setMyCommands in Bot API mode", exc_info=True)
        except Exception:
            await self._client.aclose()
            self._client = None
            raise

        self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
        self._poll_task = None
        if self._client:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None

    async def _poll_loop(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                updates = await self._api_call(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": ["message"],
                    },
                    timeout=40.0,
                )
                backoff = 2.0
                if isinstance(updates, list):
                    for update in updates:
                        update_id = int(update.get("update_id", 0))
                        if update_id >= self._offset:
                            self._offset = update_id + 1
                        msg = update.get("message")
                        if isinstance(msg, dict):
                            incoming = self._parse_bot_api_message(msg)
                            if incoming:
                                asyncio.create_task(self._dispatch_message(incoming))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                logger.warning("Telegram Bot API polling error (%s), retrying in %.1fs", type(exc).__name__, backoff)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 2)

    async def _dispatch_message(self, incoming: IncomingMessage) -> None:
        try:
            await self.on_message(incoming)
        except Exception:
            logger.exception("Error while handling Bot API Telegram message")

    @staticmethod
    def _parse_bot_api_message(msg: dict[str, Any]) -> IncomingMessage | None:
        chat = msg.get("chat")
        if not isinstance(chat, dict) or "id" not in chat:
            return None
        sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        if sender.get("is_bot"):
            return None

        media = BotApiPollingTransport._extract_media(msg)
        text = (msg.get("text") or msg.get("caption") or "").strip()
        return IncomingMessage(
            chat_id=str(chat["id"]),
            message_id=int(msg.get("message_id", 0)),
            sender_id=str(sender["id"]) if "id" in sender else None,
            sender_username=sender.get("username"),
            is_private=(chat.get("type") == "private"),
            text=text,
            media=media,
        )

    @staticmethod
    def _extract_media(msg: dict[str, Any]) -> IncomingMedia | None:
        for key, kind, default_ext in (
            ("document", "document", ""),
            ("video", "video", ".mp4"),
            ("animation", "animation", ".mp4"),
            ("audio", "audio", ".mp3"),
            ("voice", "voice", ".ogg"),
            ("sticker", "sticker", ".webp"),
        ):
            item = msg.get(key)
            if isinstance(item, dict) and item.get("file_id"):
                mime = item.get("mime_type")
                size = item.get("file_size")
                unique_id = item.get("file_unique_id") or msg.get("message_id")
                filename = sanitize_filename(
                    item.get("file_name"),
                    fallback_stem=f"{kind}_{unique_id}",
                    mime_type=mime,
                    default_ext=default_ext,
                )
                return IncomingMedia(
                    filename=filename,
                    size=int(size) if size is not None else None,
                    mime_type=mime,
                    kind=kind,
                    raw=item["file_id"],
                )

        photos = msg.get("photo")
        if isinstance(photos, list) and photos:
            best = max(photos, key=lambda p: int(p.get("file_size") or 0))
            if best.get("file_id"):
                unique_id = best.get("file_unique_id") or msg.get("message_id")
                return IncomingMedia(
                    filename=sanitize_filename(None, fallback_stem=f"photo_{unique_id}", default_ext=".jpg"),
                    size=int(best["file_size"]) if best.get("file_size") is not None else None,
                    mime_type="image/jpeg",
                    kind="photo",
                    raw=best["file_id"],
                )
        return None

    async def send_message(self, chat_id: str, text: str, *, reply_to: int | None = None) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_to is not None:
            payload["reply_to_message_id"] = reply_to
        res = await self._api_call("sendMessage", payload, timeout=15.0)
        return int(res["message_id"]) if isinstance(res, dict) and "message_id" in res else None

    async def edit_message(self, chat_id: str, message_id: int, text: str) -> None:
        try:
            await self._api_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout=15.0,
            )
        except Exception:
            logger.debug("Ignoring Bot API editMessageText error", exc_info=True)

    async def delete_messages(self, chat_id: str, message_ids: list[int]) -> None:
        for mid in message_ids:
            try:
                await self._api_call("deleteMessage", {"chat_id": chat_id, "message_id": mid}, timeout=15.0)
            except Exception:
                logger.debug("Ignoring Bot API deleteMessage error", exc_info=True)

    async def open_media_stream(self, media: IncomingMedia) -> AsyncIterator[bytes]:
        if media.size is not None and media.size > BOT_API_MAX_FILE_BYTES:
            raise ValueError(
                "File exceeds Telegram Bot API 20 MB limit. Configure API ID and API Hash in Foxel System Settings to enable MTProto mode (up to 2 GB)."
            )
        file_info = await self._api_call("getFile", {"file_id": media.raw}, timeout=20.0)
        file_path = file_info.get("file_path") if isinstance(file_info, dict) else None
        if not file_path:
            raise ValueError("Telegram Bot API did not return a downloadable file_path")
        if not self._client:
            raise RuntimeError("Bot API HTTP client is not initialized")
        download_url = f"{self._file_base_url}/{file_path}"
        async with self._client.stream("GET", download_url, timeout=httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=15.0)) as resp:
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes(chunk_size=MTPROTO_CHUNK_SIZE):
                if chunk:
                    yield chunk
