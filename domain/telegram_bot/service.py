from __future__ import annotations

import asyncio
import json
import logging
import shlex
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import HTTPException
from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from domain.config import ConfigService, VERSION
from domain.virtual_fs import VirtualFSService

from .transfer import (
    TransferEngine,
    TransferOutcome,
    finish_telegram_task,
    mark_telegram_task_running,
    register_telegram_task,
)
from .transports import (
    BaseBotTransport,
    BotApiPollingTransport,
    IncomingMedia,
    IncomingMessage,
    MTProtoBotTransport,
)
from .types import (
    TelegramBotConfig,
    TelegramBotStatus,
    TelegramBotTestResult,
    TelegramTransferRecord,
    UserSessionSendCodeRequest,
    UserSessionSendCodeResponse,
    UserSessionVerifyRequest,
    UserSessionVerifyResponse,
)
from .utils import (
    TelegramMessageLink,
    build_httpx_proxy,
    build_string_session,
    build_telethon_proxy,
    format_bytes,
    normalize_vfs_path,
    parse_telegram_link,
    render_progress_bar,
    resolve_user_dir,
)

logger = logging.getLogger(__name__)

TELEGRAM_BOT_CONFIG_KEY = "TELEGRAM_BOT_CONFIG"
MAX_RECENT_TRANSFERS = 50
MAX_LINKS_BATCH = 100
MAX_SCRIPT_LINES = 100
MAX_SCRIPT_BYTES = 256 * 1024
PENDING_LOGIN_TTL = 300.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _ChatState:
    custom_dir: str | None = None
    temp_dir: str | None = None
    auto_delete: bool | None = None


@dataclass
class _ActiveTransfer:
    task_id: str
    chat_id: str
    source_message_id: int
    reply_message_id: int | None
    record: TelegramTransferRecord
    asyncio_task: asyncio.Task


@dataclass
class _PendingUserLogin:
    login_id: str
    phone: str
    phone_code_hash: str
    client: TelegramClient
    created_at: float


class TelegramBotService:
    def __init__(self) -> None:
        self._lifecycle_lock = asyncio.Lock()
        self._config: TelegramBotConfig = TelegramBotConfig()
        self._transport: BaseBotTransport | None = None
        self._state: str = "stopped"  # stopped | starting | running | error
        self._last_error: str | None = None
        self._started_at: str | None = None

        self._transfer_engine = TransferEngine()
        self._semaphore = asyncio.Semaphore(self._config.max_concurrency)
        self._chat_states: dict[str, _ChatState] = {}
        self._active_transfers: dict[str, _ActiveTransfer] = {}
        self._reply_msg_to_task: dict[tuple[str, int], str] = {}
        self._recent_transfers: deque[TelegramTransferRecord] = deque(maxlen=MAX_RECENT_TRANSFERS)
        self._completed_count: int = 0
        self._failed_count: int = 0
        self._pending_logins: dict[str, _PendingUserLogin] = {}

    async def load_config(self) -> TelegramBotConfig:
        raw = await ConfigService.get(TELEGRAM_BOT_CONFIG_KEY, "")
        if not raw:
            self._config = TelegramBotConfig()
            return self._config
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(data, dict):
                self._config = TelegramBotConfig(**data)
            else:
                self._config = TelegramBotConfig()
        except Exception:
            logger.warning("Failed to parse TELEGRAM_BOT_CONFIG; falling back to defaults")
            self._config = TelegramBotConfig()
        return self._config

    async def get_config(self) -> TelegramBotConfig:
        return await self.load_config()

    async def save_config(self, config: TelegramBotConfig) -> TelegramBotStatus:
        validated = TelegramBotConfig.model_validate(config.model_dump())
        await ConfigService.set(TELEGRAM_BOT_CONFIG_KEY, validated.model_dump_json())
        self._config = validated
        await self.reload()
        return self.get_status()

    def get_status(self) -> TelegramBotStatus:
        transport = self._transport
        return TelegramBotStatus(
            enabled=self._config.enabled,
            running=(self._state == "running" and transport is not None),
            state=self._state,  # type: ignore[arg-type]
            mode=(transport.mode if transport else "none"),  # type: ignore[arg-type]
            bot_username=transport.bot_username if transport else None,
            bot_id=transport.bot_id if transport else None,
            user_client_connected=bool(transport.user_client_connected) if transport else False,
            user_username=transport.user_username if transport else None,
            target_dir=self._config.target_dir,
            active_tasks=len(self._active_transfers),
            completed_tasks=self._completed_count,
            failed_tasks=self._failed_count,
            last_error=self._last_error,
            started_at=self._started_at,
            recent_transfers=list(self._recent_transfers),
        )

    async def start(self, *, force: bool = False) -> TelegramBotStatus:
        async with self._lifecycle_lock:
            await self._start_unlocked(force=force)
            return self.get_status()

    async def stop(self) -> TelegramBotStatus:
        async with self._lifecycle_lock:
            await self._stop_unlocked()
            return self.get_status()

    async def reload(self) -> TelegramBotStatus:
        async with self._lifecycle_lock:
            await self._stop_unlocked()
            await self._start_unlocked(force=False)
            return self.get_status()

    async def _start_unlocked(self, *, force: bool) -> None:
        config = await self.load_config()
        self._semaphore = asyncio.Semaphore(max(1, config.max_concurrency))

        if not force and not config.enabled:
            self._state = "stopped"
            self._last_error = None
            return

        if not config.bot_token:
            self._state = "error" if (config.enabled or force) else "stopped"
            self._last_error = "Bot Token is not configured" if (config.enabled or force) else None
            return

        if self._transport is not None and self._state == "running":
            return

        self._state = "starting"
        self._last_error = None

        transport: BaseBotTransport
        if config.has_mtproto_credentials():
            transport = MTProtoBotTransport(
                config,
                on_message=self.handle_incoming_message,
                on_messages_deleted=self.handle_messages_deleted,
                on_fatal_error=self._on_transport_fatal_error,
            )
        else:
            transport = BotApiPollingTransport(
                config,
                on_message=self.handle_incoming_message,
                on_messages_deleted=self.handle_messages_deleted,
                on_fatal_error=self._on_transport_fatal_error,
            )

        try:
            await transport.start()
            self._transport = transport
            self._state = "running"
            self._started_at = _utc_now_iso()
            self._last_error = None
            logger.info(
                "Telegram Bot started in %s mode as @%s (target_dir=%s)",
                transport.mode,
                transport.bot_username or transport.bot_id,
                config.target_dir,
            )
        except Exception as exc:
            self._transport = None
            self._state = "error"
            self._started_at = None
            self._last_error = str(exc) or type(exc).__name__
            logger.error("Failed to start Telegram Bot: %s", type(exc).__name__)
            try:
                await transport.stop()
            except Exception:
                pass

    async def _stop_unlocked(self) -> None:
        for active in list(self._active_transfers.values()):
            if not active.asyncio_task.done():
                active.asyncio_task.cancel()
        if self._active_transfers:
            await asyncio.gather(
                *(a.asyncio_task for a in self._active_transfers.values()),
                return_exceptions=True,
            )
        self._active_transfers.clear()
        self._reply_msg_to_task.clear()

        if self._transport is not None:
            try:
                await self._transport.stop()
            except Exception:
                logger.debug("Error while stopping Telegram transport", exc_info=True)
            self._transport = None

        await self._cleanup_pending_logins(force_all=True)
        self._state = "stopped"
        self._started_at = None

    def _on_transport_fatal_error(self, err_msg: str) -> None:
        self._state = "error"
        self._last_error = err_msg

    # ------------------------------------------------------------------
    # Authorization & per-chat state helpers
    # ------------------------------------------------------------------

    def is_authorized(self, msg: IncomingMessage) -> bool:
        cfg = self._config
        if cfg.allowed_chats:
            if msg.chat_id not in cfg.allowed_chats:
                return False
        if cfg.allowed_users:
            allowed_lower = {u.lower() for u in cfg.allowed_users}
            username_ok = bool(msg.sender_username and msg.sender_username.lower() in allowed_lower)
            id_ok = bool(msg.sender_id and msg.sender_id in cfg.allowed_users)
            if not (username_ok or id_ok):
                return False
        return True

    def _get_chat_state(self, chat_id: str) -> _ChatState:
        state = self._chat_states.get(chat_id)
        if state is None:
            state = _ChatState()
            self._chat_states[chat_id] = state
        return state

    def get_effective_dir(self, chat_id: str, *, consume_temp: bool = False) -> tuple[str, bool]:
        state = self._get_chat_state(chat_id)
        if state.temp_dir:
            target = state.temp_dir
            if consume_temp:
                state.temp_dir = None
            return target, True
        return state.custom_dir or self._config.target_dir, False

    def get_effective_auto_delete(self, chat_id: str) -> bool:
        state = self._get_chat_state(chat_id)
        if state.auto_delete is not None:
            return state.auto_delete
        return self._config.auto_delete

    # ------------------------------------------------------------------
    # Incoming message & deletion handlers
    # ------------------------------------------------------------------

    async def handle_messages_deleted(self, chat_id: str | None, deleted_ids: list[int]) -> None:
        deleted_set = set(deleted_ids)
        to_cancel: list[_ActiveTransfer] = []
        for active in list(self._active_transfers.values()):
            if chat_id is not None and active.chat_id != chat_id:
                continue
            if active.reply_message_id is not None and active.reply_message_id in deleted_set:
                to_cancel.append(active)
        for active in to_cancel:
            if not active.asyncio_task.done():
                active.asyncio_task.cancel()

    async def handle_incoming_message(self, msg: IncomingMessage) -> None:
        if not self.is_authorized(msg):
            if msg.is_private and self._transport:
                await self._safe_send(
                    msg.chat_id,
                    "Unauthorized. Ask the Foxel administrator to add your Telegram username or user ID to Allowed Users.",
                    reply_to=msg.message_id,
                )
            return

        text = msg.text.strip()

        # 1. Batch script file (.t2o / .t2f)
        if msg.media and msg.media.filename.lower().endswith((".t2o", ".t2f")):
            await self._handle_batch_script(msg)
            return

        # 2. Commands
        if text.startswith("/"):
            await self._handle_command(msg, text)
            return

        # 3. Direct or forwarded media file
        if msg.media is not None:
            await self._enqueue_media_transfer(msg, msg.media, source="telegram_file")
            return

        # 4. Direct Telegram message link (including restricted content)
        link = parse_telegram_link(text)
        if link is not None:
            await self._enqueue_link_transfer(msg, link)
            return

    def _parse_command(self, text: str) -> tuple[str, list[str]]:
        try:
            parts = shlex.split(text)
        except ValueError:
            parts = text.split()
        if not parts:
            return "", []
        cmd_raw = parts[0]
        if "@" in cmd_raw:
            cmd_name, target_bot = cmd_raw.split("@", 1)
            bot_username = self._transport.bot_username if self._transport else None
            if bot_username and target_bot.lower() != bot_username.lower():
                return "__ignore__", []
            cmd_raw = cmd_name
        return cmd_raw.lower(), parts[1:]

    async def _handle_command(self, msg: IncomingMessage, text: str) -> None:
        cmd, args = self._parse_command(text)
        if cmd == "__ignore__" or not cmd:
            return

        if cmd == "/start":
            mode_label = "MTProto (up to 2 GB)" if (self._transport and self._transport.mode == "mtproto") else "Bot API (up to 20 MB)"
            cur_dir, is_temp = self.get_effective_dir(msg.chat_id)
            dir_note = f"{cur_dir} (temporary)" if is_temp else cur_dir
            await self._safe_send(
                msg.chat_id,
                (
                    f"Foxel Telegram Bot is ready!\n\n"
                    f"Mode: {mode_label}\n"
                    f"Target Directory: {dir_note}\n"
                    f"Auto Delete: {'ON' if self.get_effective_auto_delete(msg.chat_id) else 'OFF'}\n\n"
                    f"Send or forward any file, video, photo, audio, or a https://t.me/... link to save it directly into Foxel.\n"
                    f"Use /help to view all commands."
                ),
                reply_to=msg.message_id,
            )
            return

        if cmd == "/help":
            await self._safe_send(
                msg.chat_id,
                (
                    "Foxel Telegram Bot Commands:\n\n"
                    "• Send / forward files, photos, videos, audio, stickers -> save to Foxel\n"
                    "• Send a https://t.me/... link -> save media (supports restricted channels when User Session is configured)\n"
                    "• Send a .t2o / .t2f script file -> execute commands & links in batch\n\n"
                    "/dir - Show current save directory\n"
                    "/dir <path> - Set save directory (absolute /path or relative subdir)\n"
                    "/dir temp <path> - Set one-time save directory for next transfer\n"
                    "/dir temp cancel - Cancel temporary save directory\n"
                    "/dir reset - Reset save directory to Foxel default\n"
                    "/ls [path] - List folders in Foxel VFS\n"
                    "/url <http_url> - Download file from URL directly to Foxel\n"
                    "/links <t.me_link> <count> - Transfer consecutive messages (1-100)\n"
                    "/autoDelete - Toggle auto-deleting original message after transfer\n"
                    "/status - Show active transfer tasks\n"
                    "/cancel <id|all> - Cancel an active transfer task\n"
                    "/version - Show Foxel version and bot status"
                ),
                reply_to=msg.message_id,
            )
            return

        if cmd == "/dir":
            await self._handle_dir_command(msg, args)
            return

        if cmd == "/ls":
            await self._handle_ls_command(msg, args)
            return

        if cmd == "/url":
            if not args:
                await self._safe_send(msg.chat_id, "Usage: /url https://example.com/file.zip", reply_to=msg.message_id)
                return
            await self._enqueue_url_transfer(msg, args[0])
            return

        if cmd == "/links":
            await self._handle_links_command(msg, args)
            return

        if cmd == "/autodelete":
            state = self._get_chat_state(msg.chat_id)
            next_val = not self.get_effective_auto_delete(msg.chat_id)
            state.auto_delete = next_val
            await self._safe_send(
                msg.chat_id,
                f"Auto delete original message: {'ON' if next_val else 'OFF'}",
                reply_to=msg.message_id,
            )
            return

        if cmd in ("/status", "/tasks"):
            await self._handle_status_command(msg)
            return

        if cmd == "/cancel":
            await self._handle_cancel_command(msg, args)
            return

        if cmd == "/version":
            mode_label = self._transport.mode if self._transport else "none"
            user_ok = bool(self._transport and self._transport.user_client_connected)
            await self._safe_send(
                msg.chat_id,
                (
                    f"Foxel {VERSION}\n"
                    f"Transport: {mode_label}\n"
                    f"Restricted Content Session: {'Connected' if user_ok else 'Not configured'}\n"
                    f"Default Directory: {self._config.target_dir}"
                ),
                reply_to=msg.message_id,
            )
            return

        await self._safe_send(msg.chat_id, f"Unknown command: {cmd}\nUse /help to see available commands.", reply_to=msg.message_id)

    async def _handle_dir_command(self, msg: IncomingMessage, args: list[str]) -> None:
        state = self._get_chat_state(msg.chat_id)
        if not args:
            cur_dir, is_temp = self.get_effective_dir(msg.chat_id)
            suffix = " (temporary - applies to next transfer only)" if is_temp else ""
            await self._safe_send(
                msg.chat_id,
                f"Current directory: {cur_dir}{suffix}\nDefault directory: {self._config.target_dir}",
                reply_to=msg.message_id,
            )
            return

        sub = args[0].lower()
        if sub == "reset":
            state.custom_dir = None
            state.temp_dir = None
            await self._safe_send(
                msg.chat_id,
                f"Directory reset to default: {self._config.target_dir}",
                reply_to=msg.message_id,
            )
            return

        if sub == "temp":
            if len(args) < 2:
                await self._safe_send(
                    msg.chat_id,
                    "Usage:\n/dir temp <path>\n/dir temp cancel",
                    reply_to=msg.message_id,
                )
                return
            if args[1].lower() == "cancel":
                state.temp_dir = None
                cur_dir, _ = self.get_effective_dir(msg.chat_id)
                await self._safe_send(
                    msg.chat_id,
                    f"Temporary directory cancelled.\nCurrent directory: {cur_dir}",
                    reply_to=msg.message_id,
                )
                return
            raw_path = " ".join(args[1:])
            try:
                resolved = resolve_user_dir(raw_path, self._config.target_dir)
                await self._transfer_engine.ensure_directory(resolved, auto_create=self._config.auto_create_dir)
            except Exception as exc:
                await self._safe_send(msg.chat_id, f"Invalid directory: {exc}", reply_to=msg.message_id)
                return
            state.temp_dir = resolved
            await self._safe_send(
                msg.chat_id,
                f"Temporary directory set to: {resolved}\n(Will revert after the next transfer.)",
                reply_to=msg.message_id,
            )
            return

        raw_path = " ".join(args)
        try:
            resolved = resolve_user_dir(raw_path, self._config.target_dir)
            await self._transfer_engine.ensure_directory(resolved, auto_create=self._config.auto_create_dir)
        except Exception as exc:
            await self._safe_send(msg.chat_id, f"Invalid directory: {exc}", reply_to=msg.message_id)
            return
        state.custom_dir = resolved
        state.temp_dir = None
        await self._safe_send(msg.chat_id, f"Directory set to: {resolved}", reply_to=msg.message_id)

    async def _handle_ls_command(self, msg: IncomingMessage, args: list[str]) -> None:
        cur_dir, _ = self.get_effective_dir(msg.chat_id)
        try:
            target = resolve_user_dir(" ".join(args), cur_dir) if args else cur_dir
            listing = await VirtualFSService.list_virtual_dir(target, page_num=1, page_size=50)
            items = listing.get("items") or []
        except Exception as exc:
            await self._safe_send(msg.chat_id, f"Failed to list directory: {exc}", reply_to=msg.message_id)
            return

        dirs = [item["name"] for item in items if item.get("is_dir")]
        files_count = sum(1 for item in items if not item.get("is_dir"))
        lines = [f"Directory: {target}"]
        if dirs:
            lines.append("Folders:")
            for name in dirs[:30]:
                full = f"/{name}" if target == "/" else f"{target}/{name}"
                lines.append(f"  📁 {full}")
            if len(dirs) > 30:
                lines.append(f"  ... and {len(dirs) - 30} more folders")
        else:
            lines.append("(No subfolders)")
        lines.append(f"Files in folder: {files_count}")
        await self._safe_send(msg.chat_id, "\n".join(lines), reply_to=msg.message_id)

    async def _handle_links_command(self, msg: IncomingMessage, args: list[str]) -> None:
        if len(args) != 2:
            await self._safe_send(
                msg.chat_id,
                "Usage: /links <message_link> <count>\nExample: /links https://t.me/c/123456/100 5",
                reply_to=msg.message_id,
            )
            return
        base_link = parse_telegram_link(args[0])
        if base_link is None:
            await self._safe_send(msg.chat_id, "Invalid Telegram message link.", reply_to=msg.message_id)
            return
        try:
            count = int(args[1])
        except ValueError:
            await self._safe_send(msg.chat_id, "Count must be an integer.", reply_to=msg.message_id)
            return
        if not (1 <= count <= MAX_LINKS_BATCH):
            await self._safe_send(
                msg.chat_id,
                f"Count must be between 1 and {MAX_LINKS_BATCH}.",
                reply_to=msg.message_id,
            )
            return

        await self._safe_send(
            msg.chat_id,
            f"Queued {count} consecutive message links starting from {base_link.to_url()}",
            reply_to=msg.message_id,
        )
        for offset in range(count):
            target_link = base_link.with_message_id(base_link.message_id + offset)
            await self._enqueue_link_transfer(msg, target_link)

    async def _handle_batch_script(self, msg: IncomingMessage) -> None:
        if not self._transport or not msg.media:
            return
        try:
            raw_bytes = await self._transport.read_small_media_bytes(msg.media, max_bytes=MAX_SCRIPT_BYTES)
            content = raw_bytes.decode("utf-8", errors="replace")
        except Exception as exc:
            await self._safe_send(msg.chat_id, f"Failed to read batch script: {exc}", reply_to=msg.message_id)
            return

        lines = [line.strip() for line in content.splitlines() if line.strip() and not line.strip().startswith("#")]
        if not lines:
            await self._safe_send(msg.chat_id, "Batch script is empty.", reply_to=msg.message_id)
            return
        if len(lines) > MAX_SCRIPT_LINES:
            await self._safe_send(
                msg.chat_id,
                f"Batch script has too many lines (max {MAX_SCRIPT_LINES}).",
                reply_to=msg.message_id,
            )
            return

        await self._safe_send(
            msg.chat_id,
            f"Running batch script {msg.media.filename} ({len(lines)} lines)...",
            reply_to=msg.message_id,
        )
        for line in lines:
            synthetic = IncomingMessage(
                chat_id=msg.chat_id,
                message_id=msg.message_id,
                sender_id=msg.sender_id,
                sender_username=msg.sender_username,
                is_private=msg.is_private,
                text=line,
                media=None,
            )
            await self.handle_incoming_message(synthetic)

    async def _handle_status_command(self, msg: IncomingMessage) -> None:
        chat_tasks = [a for a in self._active_transfers.values() if a.chat_id == msg.chat_id]
        cur_dir, is_temp = self.get_effective_dir(msg.chat_id)
        lines = [
            f"Foxel Telegram Bot Status",
            f"Target Directory: {cur_dir}{' (temp)' if is_temp else ''}",
            f"Active: {len(self._active_transfers)} | Completed: {self._completed_count} | Failed: {self._failed_count}",
        ]
        if chat_tasks:
            lines.append("")
            for active in chat_tasks:
                rec = active.record
                pct = (
                    (rec.bytes_done / rec.bytes_total * 100.0)
                    if rec.bytes_total and rec.bytes_total > 0
                    else None
                )
                bar = render_progress_bar(pct, width=10)
                pct_str = f"{pct:.1f}%" if pct is not None else "..."
                lines.append(
                    f"[{rec.task_id[:8]}] {rec.filename}\n"
                    f"  {bar} {pct_str} ({format_bytes(rec.bytes_done)} / {format_bytes(rec.bytes_total)}) [{rec.status}]"
                )
        else:
            lines.append("\nNo active transfers in this chat.")
        await self._safe_send(msg.chat_id, "\n".join(lines), reply_to=msg.message_id)

    async def _handle_cancel_command(self, msg: IncomingMessage, args: list[str]) -> None:
        if not args:
            await self._safe_send(msg.chat_id, "Usage: /cancel <task_id_prefix|all>", reply_to=msg.message_id)
            return
        target = args[0].strip().lower()
        cancelled = 0
        for active in list(self._active_transfers.values()):
            if active.chat_id != msg.chat_id:
                continue
            if target == "all" or active.task_id.lower().startswith(target):
                if not active.asyncio_task.done():
                    active.asyncio_task.cancel()
                    cancelled += 1
        if cancelled:
            await self._safe_send(msg.chat_id, f"Cancelled {cancelled} transfer task(s).", reply_to=msg.message_id)
        else:
            await self._safe_send(msg.chat_id, "No matching active transfer task found.", reply_to=msg.message_id)

    # ------------------------------------------------------------------
    # Transfer scheduling & execution
    # ------------------------------------------------------------------

    async def _enqueue_media_transfer(
        self,
        msg: IncomingMessage,
        media: IncomingMedia,
        *,
        source: str,
    ) -> None:
        dest_dir, _ = self.get_effective_dir(msg.chat_id, consume_temp=True)
        sender_label = msg.sender_username or msg.sender_id
        task_id = register_telegram_task(
            source=source,
            filename=media.filename,
            dest_dir=dest_dir,
            chat_id=msg.chat_id,
            sender=sender_label,
        )
        record = TelegramTransferRecord(
            task_id=task_id,
            source=source,  # type: ignore[arg-type]
            filename=media.filename,
            target_path=dest_dir,
            chat_id=msg.chat_id,
            sender=sender_label,
            status="pending",
            bytes_done=0,
            bytes_total=media.size,
            created_at=_utc_now_iso(),
        )
        self._recent_transfers.appendleft(record)

        reply_id = await self._safe_send(
            msg.chat_id,
            f"⏳ Queued [{task_id[:8]}]\nFile: {media.filename}\nSize: {format_bytes(media.size)}\nDir: {dest_dir}",
            reply_to=msg.message_id,
        )

        async def _runner() -> None:
            await self._run_transfer_job(
                task_id=task_id,
                record=record,
                msg=msg,
                reply_message_id=reply_id,
                dest_dir=dest_dir,
                executor=lambda on_progress: self._execute_media_transfer(
                    task_id=task_id,
                    dest_dir=dest_dir,
                    media=media,
                    on_progress=on_progress,
                ),
            )

        task = asyncio.create_task(_runner())
        self._register_active(task_id, msg.chat_id, msg.message_id, reply_id, record, task)

    async def _enqueue_link_transfer(self, msg: IncomingMessage, link: TelegramMessageLink) -> None:
        dest_dir, _ = self.get_effective_dir(msg.chat_id, consume_temp=True)
        sender_label = msg.sender_username or msg.sender_id
        placeholder_name = link.to_url()
        task_id = register_telegram_task(
            source="telegram_link",
            filename=placeholder_name,
            dest_dir=dest_dir,
            chat_id=msg.chat_id,
            sender=sender_label,
        )
        record = TelegramTransferRecord(
            task_id=task_id,
            source="telegram_link",
            filename=placeholder_name,
            target_path=dest_dir,
            chat_id=msg.chat_id,
            sender=sender_label,
            status="pending",
            bytes_done=0,
            bytes_total=None,
            created_at=_utc_now_iso(),
        )
        self._recent_transfers.appendleft(record)

        reply_id = await self._safe_send(
            msg.chat_id,
            f"⏳ Queued link [{task_id[:8]}]\nLink: {placeholder_name}\nDir: {dest_dir}",
            reply_to=msg.message_id,
        )

        async def _executor(on_progress):
            if not self._transport:
                raise RuntimeError("Telegram bot transport is not running")
            media = await self._transport.fetch_link_media(link)
            record.filename = media.filename
            record.bytes_total = media.size
            return await self._execute_media_transfer(
                task_id=task_id,
                dest_dir=dest_dir,
                media=media,
                on_progress=on_progress,
            )

        async def _runner() -> None:
            await self._run_transfer_job(
                task_id=task_id,
                record=record,
                msg=msg,
                reply_message_id=reply_id,
                dest_dir=dest_dir,
                executor=_executor,
            )

        task = asyncio.create_task(_runner())
        self._register_active(task_id, msg.chat_id, msg.message_id, reply_id, record, task)

    async def _enqueue_url_transfer(self, msg: IncomingMessage, url: str) -> None:
        dest_dir, _ = self.get_effective_dir(msg.chat_id, consume_temp=True)
        sender_label = msg.sender_username or msg.sender_id
        task_id = register_telegram_task(
            source="url",
            filename=url,
            dest_dir=dest_dir,
            chat_id=msg.chat_id,
            sender=sender_label,
        )
        record = TelegramTransferRecord(
            task_id=task_id,
            source="url",
            filename=url,
            target_path=dest_dir,
            chat_id=msg.chat_id,
            sender=sender_label,
            status="pending",
            bytes_done=0,
            bytes_total=None,
            created_at=_utc_now_iso(),
        )
        self._recent_transfers.appendleft(record)

        reply_id = await self._safe_send(
            msg.chat_id,
            f"⏳ Queued URL [{task_id[:8]}]\nURL: {url}\nDir: {dest_dir}",
            reply_to=msg.message_id,
        )

        async def _executor(on_progress):
            proxy_url: str | None = None
            if self._config.proxy_protocol == "http" and self._config.proxy_host and self._config.proxy_port:
                proxy_url = build_httpx_proxy(self._config)
            outcome = await self._transfer_engine.download_url_to_vfs(
                task_id=task_id,
                url=url,
                dest_dir=dest_dir,
                conflict_strategy=self._config.conflict_strategy,
                auto_create_dir=self._config.auto_create_dir,
                proxy_url=proxy_url,
                on_progress=on_progress,
            )
            record.filename = outcome.filename
            return outcome

        async def _runner() -> None:
            await self._run_transfer_job(
                task_id=task_id,
                record=record,
                msg=msg,
                reply_message_id=reply_id,
                dest_dir=dest_dir,
                executor=_executor,
            )

        task = asyncio.create_task(_runner())
        self._register_active(task_id, msg.chat_id, msg.message_id, reply_id, record, task)

    def _register_active(
        self,
        task_id: str,
        chat_id: str,
        source_message_id: int,
        reply_message_id: int | None,
        record: TelegramTransferRecord,
        asyncio_task: asyncio.Task,
    ) -> None:
        self._active_transfers[task_id] = _ActiveTransfer(
            task_id=task_id,
            chat_id=chat_id,
            source_message_id=source_message_id,
            reply_message_id=reply_message_id,
            record=record,
            asyncio_task=asyncio_task,
        )
        if reply_message_id is not None:
            self._reply_msg_to_task[(chat_id, reply_message_id)] = task_id

    async def _execute_media_transfer(
        self,
        *,
        task_id: str,
        dest_dir: str,
        media: IncomingMedia,
        on_progress,
    ) -> TransferOutcome:
        if not self._transport:
            raise RuntimeError("Telegram bot transport is not running")
        return await self._transfer_engine.stream_to_vfs(
            task_id=task_id,
            dest_dir=dest_dir,
            filename=media.filename,
            data_iter=self._transport.open_media_stream(media),
            total_size=media.size,
            conflict_strategy=self._config.conflict_strategy,
            auto_create_dir=self._config.auto_create_dir,
            on_progress=on_progress,
        )

    async def _run_transfer_job(
        self,
        *,
        task_id: str,
        record: TelegramTransferRecord,
        msg: IncomingMessage,
        reply_message_id: int | None,
        dest_dir: str,
        executor,
    ) -> None:
        started_monotonic = 0.0
        last_edit = 0.0

        async def on_progress(bytes_done: int, total_bytes: int | None, speed: float) -> None:
            nonlocal last_edit
            record.bytes_done = bytes_done
            if total_bytes is not None:
                record.bytes_total = total_bytes
            now = time.monotonic()
            if reply_message_id is None or now - last_edit < 2.5:
                return
            last_edit = now
            pct = (bytes_done / total_bytes * 100.0) if total_bytes and total_bytes > 0 else None
            bar = render_progress_bar(pct)
            pct_text = f"{pct:.1f}%" if pct is not None else "streaming"
            await self._safe_edit(
                msg.chat_id,
                reply_message_id,
                (
                    f"⬇️ Transferring [{task_id[:8]}]\n"
                    f"File: {record.filename}\n"
                    f"{bar} {pct_text}\n"
                    f"{format_bytes(bytes_done)} / {format_bytes(total_bytes)} · {format_bytes(speed)}/s\n"
                    f"Dir: {dest_dir}"
                ),
            )

        try:
            async with self._semaphore:
                record.status = "running"
                mark_telegram_task_running(task_id)
                started_monotonic = time.monotonic()
                if reply_message_id is not None:
                    await self._safe_edit(
                        msg.chat_id,
                        reply_message_id,
                        f"⬇️ Starting [{task_id[:8]}]\nFile: {record.filename}\nDir: {dest_dir}",
                    )
                outcome: TransferOutcome = await executor(on_progress)

            elapsed = max(0.01, time.monotonic() - started_monotonic)
            record.filename = outcome.filename
            record.target_path = outcome.final_path
            record.bytes_done = outcome.size
            record.bytes_total = outcome.size
            record.finished_at = _utc_now_iso()

            if outcome.skipped:
                record.status = "skipped"
                self._completed_count += 1
                finish_telegram_task(
                    task_id,
                    success=True,
                    result={"path": outcome.final_path, "skipped": True},
                )
                if reply_message_id is not None:
                    await self._safe_edit(
                        msg.chat_id,
                        reply_message_id,
                        f"⏭️ Skipped (already exists)\nPath: {outcome.final_path}",
                    )
            else:
                record.status = "success"
                self._completed_count += 1
                finish_telegram_task(
                    task_id,
                    success=True,
                    result={"path": outcome.final_path, "size": outcome.size},
                )
                if reply_message_id is not None:
                    await self._safe_edit(
                        msg.chat_id,
                        reply_message_id,
                        (
                            f"✅ Saved to Foxel\n"
                            f"Path: {outcome.final_path}\n"
                            f"Size: {format_bytes(outcome.size)} ({elapsed:.1f}s)"
                        ),
                    )
                if self.get_effective_auto_delete(msg.chat_id) and self._transport:
                    await self._transport.delete_messages(msg.chat_id, [msg.message_id])

        except asyncio.CancelledError:
            record.status = "cancelled"
            record.error = "Cancelled"
            record.finished_at = _utc_now_iso()
            finish_telegram_task(task_id, success=False, error="Transfer cancelled")
            if reply_message_id is not None:
                await self._safe_edit(
                    msg.chat_id,
                    reply_message_id,
                    f"🛑 Cancelled [{task_id[:8]}]\nFile: {record.filename}",
                )
        except Exception as exc:
            err_text = str(exc) or type(exc).__name__
            record.status = "failed"
            record.error = err_text
            record.finished_at = _utc_now_iso()
            self._failed_count += 1
            finish_telegram_task(task_id, success=False, error=err_text)
            logger.error("Telegram transfer %s failed: %s", task_id, type(exc).__name__)
            if reply_message_id is not None:
                await self._safe_edit(
                    msg.chat_id,
                    reply_message_id,
                    f"❌ Transfer failed [{task_id[:8]}]\nFile: {record.filename}\nError: {err_text}",
                )
        finally:
            self._active_transfers.pop(task_id, None)
            if reply_message_id is not None:
                self._reply_msg_to_task.pop((msg.chat_id, reply_message_id), None)

    async def _safe_send(self, chat_id: str, text: str, *, reply_to: int | None = None) -> int | None:
        if not self._transport:
            return None
        try:
            return await self._transport.send_message(chat_id, text, reply_to=reply_to)
        except Exception:
            logger.debug("Failed to send Telegram message", exc_info=True)
            return None

    async def _safe_edit(self, chat_id: str, message_id: int, text: str) -> None:
        if not self._transport:
            return
        try:
            await self._transport.edit_message(chat_id, message_id, text)
        except Exception:
            logger.debug("Failed to edit Telegram message", exc_info=True)

    # ------------------------------------------------------------------
    # Connection testing & User Session interactive login helpers
    # ------------------------------------------------------------------

    async def test_connection(self, candidate: TelegramBotConfig | None = None) -> TelegramBotTestResult:
        cfg = candidate if candidate is not None else await self.load_config()
        if not cfg.bot_token:
            raise ValueError("Bot Token is required")

        target_exists = False
        try:
            target_exists = await VirtualFSService.path_is_directory(normalize_vfs_path(cfg.target_dir))
        except HTTPException:
            target_exists = False
        except Exception:
            target_exists = False

        if cfg.has_mtproto_credentials():
            proxy = build_telethon_proxy(cfg)
            bot_client = TelegramClient(StringSession(), int(cfg.api_id), cfg.api_hash, proxy=proxy)
            bot_username: str | None = None
            bot_id: int | None = None
            try:
                await bot_client.start(bot_token=cfg.bot_token)
                me = await bot_client.get_me()
                bot_id = int(me.id) if me else None
                bot_username = getattr(me, "username", None)
            finally:
                await bot_client.disconnect()

            user_valid: bool | None = None
            user_username: str | None = None
            if cfg.user_session_string:
                user_client = TelegramClient(
                    build_string_session(cfg.user_session_string),
                    int(cfg.api_id),
                    cfg.api_hash,
                    proxy=proxy,
                )
                try:
                    await user_client.connect()
                    user_valid = bool(await user_client.is_user_authorized())
                    if user_valid:
                        u_me = await user_client.get_me()
                        user_username = getattr(u_me, "username", None) or str(getattr(u_me, "id", ""))
                finally:
                    await user_client.disconnect()

            msg = f"Connected to @{bot_username or bot_id} via MTProto (up to 2 GB streaming)."
            if not target_exists:
                msg += f" Target directory '{cfg.target_dir}' does not exist yet" + (
                    " (will be auto-created)." if cfg.auto_create_dir else "."
                )
            if user_valid is False:
                msg += " User Session String is invalid or expired."
            return TelegramBotTestResult(
                ok=True,
                mode="mtproto",
                bot_username=bot_username,
                bot_id=bot_id,
                target_dir_exists=target_exists,
                user_session_valid=user_valid,
                user_username=user_username,
                message=msg,
            )

        # Bot API mode check
        proxy_url = build_httpx_proxy(cfg)
        async with httpx.AsyncClient(timeout=15.0, proxy=proxy_url, trust_env=False) as client:
            resp = await client.post(f"https://api.telegram.org/bot{cfg.bot_token}/getMe")
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                raise ValueError(data.get("description") or "Telegram getMe failed")
            result = data.get("result") or {}
            bot_id = int(result["id"]) if "id" in result else None
            bot_username = result.get("username")

        msg = f"Connected to @{bot_username or bot_id} via Bot API (up to 20 MB)."
        if not target_exists:
            msg += f" Target directory '{cfg.target_dir}' does not exist yet" + (
                " (will be auto-created)." if cfg.auto_create_dir else "."
            )
        return TelegramBotTestResult(
            ok=True,
            mode="bot_api",
            bot_username=bot_username,
            bot_id=bot_id,
            target_dir_exists=target_exists,
            user_session_valid=None,
            user_username=None,
            message=msg,
        )

    async def send_user_session_code(self, req: UserSessionSendCodeRequest) -> UserSessionSendCodeResponse:
        await self._cleanup_pending_logins()
        phone = req.phone.strip()
        if not phone:
            raise ValueError("Phone number is required (international format, e.g. +8613800138000)")

        proxy_cfg = TelegramBotConfig(
            proxy_protocol=req.proxy_protocol,
            proxy_host=req.proxy_host,
            proxy_port=req.proxy_port,
            proxy_username=req.proxy_username,
            proxy_password=req.proxy_password,
        )
        client = TelegramClient(
            StringSession(),
            int(req.api_id),
            req.api_hash.strip(),
            proxy=build_telethon_proxy(proxy_cfg),
        )
        try:
            await client.connect()
            sent = await client.send_code_request(phone)
        except Exception:
            await client.disconnect()
            raise

        login_id = uuid.uuid4().hex
        self._pending_logins[login_id] = _PendingUserLogin(
            login_id=login_id,
            phone=phone,
            phone_code_hash=sent.phone_code_hash,
            client=client,
            created_at=time.monotonic(),
        )
        return UserSessionSendCodeResponse(login_id=login_id, phone=phone)

    async def verify_user_session_code(self, req: UserSessionVerifyRequest) -> UserSessionVerifyResponse:
        await self._cleanup_pending_logins()
        pending = self._pending_logins.get(req.login_id)
        if not pending:
            raise ValueError("Login session expired or not found. Please request a new code.")

        keep_pending = False
        try:
            try:
                await pending.client.sign_in(
                    phone=pending.phone,
                    code=req.code.strip(),
                    phone_code_hash=pending.phone_code_hash,
                )
            except errors.SessionPasswordNeededError:
                if not req.password:
                    keep_pending = True
                    raise ValueError("Two-step verification password is required")
                await pending.client.sign_in(password=req.password)
            except errors.PhoneCodeInvalidError as exc:
                keep_pending = True
                raise ValueError("Invalid verification code. Please check and try again.") from exc

            session_string = pending.client.session.save()
            me = await pending.client.get_me()
            username = getattr(me, "username", None)
            user_id = int(me.id) if me else None
        finally:
            if not keep_pending:
                self._pending_logins.pop(req.login_id, None)
                try:
                    await pending.client.disconnect()
                except Exception:
                    pass

        return UserSessionVerifyResponse(
            session_string=session_string,
            username=username,
            user_id=user_id,
        )

    async def _cleanup_pending_logins(self, *, force_all: bool = False) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, item in self._pending_logins.items()
            if force_all or (now - item.created_at > PENDING_LOGIN_TTL)
        ]
        for key in expired:
            pending = self._pending_logins.pop(key, None)
            if pending:
                try:
                    await pending.client.disconnect()
                except Exception:
                    pass


telegram_bot_service = TelegramBotService()
