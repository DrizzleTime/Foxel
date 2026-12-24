from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class TelegramBotConfig(BaseModel):
    enabled: bool = False
    bot_token: str = ""
    api_id: int | None = None
    api_hash: str = ""
    user_session_string: str = ""
    target_dir: str = "/"
    allowed_users: list[str] = Field(default_factory=list)
    allowed_chats: list[str] = Field(default_factory=list)
    auto_delete: bool = False
    auto_create_dir: bool = True
    conflict_strategy: Literal["rename", "overwrite", "skip"] = "rename"
    max_concurrency: int = Field(default=3, ge=1, le=10)
    proxy_protocol: Literal["", "socks5", "http"] = ""
    proxy_host: str = ""
    proxy_port: int | None = None
    proxy_username: str = ""
    proxy_password: str = ""

    @field_validator("bot_token", "api_hash", "user_session_string", "proxy_host", "proxy_username", mode="before")
    @classmethod
    def _strip_str(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("api_id", "proxy_port", mode="before")
    @classmethod
    def _parse_optional_int(cls, value: object) -> int | None:
        if value is None or value == "":
            return None
        return int(value)

    @field_validator("proxy_protocol", mode="before")
    @classmethod
    def _normalize_proxy_protocol(cls, value: object) -> str:
        if value is None:
            return ""
        text = str(value).strip().lower()
        if text not in ("", "socks5", "http"):
            raise ValueError("proxy_protocol must be '', 'socks5', or 'http'")
        return text

    @field_validator("allowed_users", "allowed_chats", mode="before")
    @classmethod
    def _normalize_str_list(cls, value: object) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            raw_items = value.replace("\n", ",").split(",")
        elif isinstance(value, (list, tuple, set)):
            raw_items = [str(item) for item in value]
        else:
            raise ValueError("Expected list or comma-separated string")
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            text = item.strip().lstrip("@")
            if text and text not in seen:
                seen.add(text)
                cleaned.append(text)
        return cleaned

    @field_validator("target_dir", mode="before")
    @classmethod
    def _normalize_target_dir(cls, value: object) -> str:
        from .utils import normalize_vfs_path

        if value is None or not str(value).strip():
            return "/"
        return normalize_vfs_path(str(value))

    @field_validator("proxy_port")
    @classmethod
    def _validate_proxy_port(cls, value: int | None) -> int | None:
        if value is not None and not (1 <= value <= 65535):
            raise ValueError("proxy_port must be between 1 and 65535")
        return value

    def has_mtproto_credentials(self) -> bool:
        return bool(self.api_id and self.api_hash)


class TelegramTransferRecord(BaseModel):
    task_id: str
    source: Literal["telegram_file", "telegram_link", "url"]
    filename: str
    target_path: str
    chat_id: str | None = None
    sender: str | None = None
    status: Literal["pending", "running", "success", "failed", "cancelled", "skipped"] = "pending"
    bytes_done: int = 0
    bytes_total: int | None = None
    error: str | None = None
    created_at: str
    finished_at: str | None = None


class TelegramBotStatus(BaseModel):
    enabled: bool = False
    running: bool = False
    state: Literal["stopped", "starting", "running", "error"] = "stopped"
    mode: Literal["none", "mtproto", "bot_api"] = "none"
    bot_username: str | None = None
    bot_id: int | None = None
    user_client_connected: bool = False
    user_username: str | None = None
    target_dir: str = "/"
    active_tasks: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    last_error: str | None = None
    started_at: str | None = None
    recent_transfers: list[TelegramTransferRecord] = Field(default_factory=list)


class TelegramBotTestRequest(BaseModel):
    config: TelegramBotConfig | None = None


class TelegramBotTestResult(BaseModel):
    ok: bool
    mode: Literal["mtproto", "bot_api"]
    bot_username: str | None = None
    bot_id: int | None = None
    target_dir_exists: bool = False
    user_session_valid: bool | None = None
    user_username: str | None = None
    message: str


class UserSessionSendCodeRequest(BaseModel):
    api_id: int
    api_hash: str
    phone: str
    proxy_protocol: Literal["", "socks5", "http"] = ""
    proxy_host: str = ""
    proxy_port: int | None = None
    proxy_username: str = ""
    proxy_password: str = ""


class UserSessionSendCodeResponse(BaseModel):
    login_id: str
    phone: str


class UserSessionVerifyRequest(BaseModel):
    login_id: str
    code: str
    password: str = ""


class UserSessionVerifyResponse(BaseModel):
    session_string: str
    username: str | None = None
    user_id: int | None = None
