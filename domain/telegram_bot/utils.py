from __future__ import annotations

import base64
import mimetypes
import posixpath
import re
import struct
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

import socks
from telethon.crypto import AuthKey
from telethon.sessions import StringSession

from .types import TelegramBotConfig


TELEGRAM_LINK_RE = re.compile(
    r"^https?://(?:t\.me|telegram\.me|telegram\.dog)/"
    r"(?:(c)/(\d+)|([A-Za-z][A-Za-z0-9_]{3,}))"
    r"(?:/(\d+))?/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)

INVALID_FILENAME_CHARS_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
MAX_FILENAME_LEN = 220


@dataclass(frozen=True)
class TelegramMessageLink:
    is_private: bool
    chat_ref: int | str
    message_id: int
    topic_id: int | None = None

    def to_url(self) -> str:
        if self.is_private:
            if self.topic_id is not None:
                return f"https://t.me/c/{self.chat_ref}/{self.topic_id}/{self.message_id}"
            return f"https://t.me/c/{self.chat_ref}/{self.message_id}"
        if self.topic_id is not None:
            return f"https://t.me/{self.chat_ref}/{self.topic_id}/{self.message_id}"
        return f"https://t.me/{self.chat_ref}/{self.message_id}"

    def with_message_id(self, message_id: int) -> "TelegramMessageLink":
        return TelegramMessageLink(
            is_private=self.is_private,
            chat_ref=self.chat_ref,
            message_id=message_id,
            topic_id=self.topic_id,
        )

    @property
    def peer_id(self) -> int | str:
        if self.is_private:
            raw = str(self.chat_ref)
            if raw.startswith("-100"):
                return int(raw)
            return int(f"-100{raw}")
        return str(self.chat_ref)


def normalize_vfs_path(path: str) -> str:
    if not isinstance(path, str):
        raise ValueError("Path must be a string")
    raw = path.strip()
    if not raw:
        return "/"
    if "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("Path contains invalid characters")
    segments = [seg for seg in raw.split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        raise ValueError("Path cannot contain '.' or '..' segments")
    return "/" + "/".join(segments)


def resolve_user_dir(input_path: str, base_dir: str) -> str:
    raw = (input_path or "").strip()
    if not raw:
        return normalize_vfs_path(base_dir)
    if raw.startswith("/"):
        return normalize_vfs_path(raw)
    base = normalize_vfs_path(base_dir)
    combined = f"{base.rstrip('/')}/{raw}" if base != "/" else f"/{raw}"
    return normalize_vfs_path(combined)


def sanitize_filename(
    filename: str | None,
    *,
    fallback_stem: str | None = None,
    mime_type: str | None = None,
    default_ext: str = "",
) -> str:
    raw = unquote((filename or "").strip())
    raw = posixpath.basename(raw.replace("\\", "/"))
    raw = INVALID_FILENAME_CHARS_RE.sub("_", raw).strip(" .")

    if not raw or raw in (".", ".."):
        stem = fallback_stem or f"tg_{int(time.time() * 1000)}"
        ext = _pick_extension(mime_type, default_ext)
        raw = f"{stem}{ext}"
    elif "." not in raw:
        ext = _pick_extension(mime_type, default_ext)
        if ext:
            raw = f"{raw}{ext}"

    if len(raw) > MAX_FILENAME_LEN:
        stem, ext = split_filename(raw)
        keep = max(1, MAX_FILENAME_LEN - len(ext))
        raw = f"{stem[:keep]}{ext}"

    return raw


def _pick_extension(mime_type: str | None, default_ext: str = "") -> str:
    if mime_type:
        clean_mime = mime_type.split(";", 1)[0].strip().lower()
        overrides = {
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "video/mp4": ".mp4",
            "audio/ogg": ".ogg",
            "audio/mpeg": ".mp3",
            "application/x-tgsticker": ".tgs",
        }
        if clean_mime in overrides:
            return overrides[clean_mime]
        if clean_mime != "application/octet-stream":
            guessed = mimetypes.guess_extension(clean_mime)
            if guessed:
                return guessed
    if default_ext:
        return default_ext if default_ext.startswith(".") else f".{default_ext}"
    return ""


def split_filename(filename: str) -> tuple[str, str]:
    if not filename:
        return "", ""
    if filename.startswith(".") and filename.count(".") == 1:
        return filename, ""
    if "." not in filename:
        return filename, ""
    stem, ext = filename.rsplit(".", 1)
    return stem, f".{ext}"


def extract_filename_from_http(url: str, headers: dict[str, str]) -> str:
    normalized_headers = {k.lower(): v for k, v in headers.items()}
    cd = normalized_headers.get("content-disposition", "")
    candidate: str | None = None

    if cd:
        match_star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;]+)", cd)
        if match_star:
            candidate = unquote(match_star.group(1).strip().strip("\"'"))
        else:
            match_plain = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)', cd)
            if match_plain:
                candidate = (match_plain.group(1) or match_plain.group(2) or "").strip().strip("\"'")

    if not candidate:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        for key in ("filename", "file_name", "name", "file", "title"):
            vals = query.get(key)
            if vals and vals[0].strip():
                candidate = vals[0].strip()
                break
        if not candidate:
            seg = parsed.path.rstrip("/").rsplit("/", 1)[-1]
            if seg:
                candidate = seg

    content_type = normalized_headers.get("content-type", "")
    return sanitize_filename(candidate, fallback_stem=f"url_{int(time.time())}", mime_type=content_type)


def parse_telegram_link(text: str) -> TelegramMessageLink | None:
    cleaned = (text or "").strip()
    match = TELEGRAM_LINK_RE.fullmatch(cleaned)
    if not match:
        return None
    is_private = bool(match.group(1))
    chat_ref: int | str = int(match.group(2)) if is_private else match.group(3)
    topic_id = int(match.group(4)) if match.group(4) else None
    message_id = int(match.group(5))
    return TelegramMessageLink(
        is_private=is_private,
        chat_ref=chat_ref,
        message_id=message_id,
        topic_id=topic_id,
    )


def format_bytes(num_bytes: int | float | None) -> str:
    if num_bytes is None:
        return "Unknown"
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


def render_progress_bar(percent: float | None, width: int = 12) -> str:
    if percent is None:
        return "░" * width
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


def build_telethon_proxy(config: TelegramBotConfig) -> tuple | None:
    if not (config.proxy_protocol and config.proxy_host and config.proxy_port):
        return None
    proto_map = {
        "socks5": socks.SOCKS5,
        "http": socks.HTTP,
    }
    proxy_type = proto_map.get(config.proxy_protocol.lower())
    if not proxy_type:
        return None
    if config.proxy_username or config.proxy_password:
        return (
            proxy_type,
            config.proxy_host,
            int(config.proxy_port),
            True,
            config.proxy_username or None,
            config.proxy_password or None,
        )
    return (proxy_type, config.proxy_host, int(config.proxy_port))


def build_httpx_proxy(config: TelegramBotConfig) -> str | None:
    if not (config.proxy_protocol and config.proxy_host and config.proxy_port):
        return None
    proto = config.proxy_protocol.lower()
    if proto == "socks5":
        try:
            import socksio  # noqa: F401
        except ImportError as exc:
            raise ValueError(
                "Bot API mode requires an HTTP proxy (or install socksio), or configure API ID and API Hash to use MTProto mode with SOCKS5 proxy."
            ) from exc
    auth = ""
    if config.proxy_username:
        auth = f"{config.proxy_username}:{config.proxy_password}@"
    return f"{proto}://{auth}{config.proxy_host}:{int(config.proxy_port)}"


def build_string_session(session_string: str) -> StringSession:
    raw_value = (session_string or "").strip()
    if not raw_value:
        raise ValueError("User session string is empty")
    try:
        return StringSession(raw_value)
    except Exception:
        pass
    if not raw_value.startswith("1"):
        try:
            return StringSession("1" + raw_value)
        except Exception:
            pass
    try:
        body = raw_value[1:] if raw_value.startswith("1") else raw_value
        raw = base64.urlsafe_b64decode(body)
        if len(raw) < 1 + 2 + 2 + 256:
            raise ValueError("Legacy session payload too short")
        dc_id = raw[0]
        ip_len = struct.unpack(">H", raw[1:3])[0]
        if len(raw) != 1 + 2 + ip_len + 2 + 256:
            raise ValueError("Legacy session payload length mismatch")
        ip = raw[3 : 3 + ip_len].decode("utf-8")
        port = struct.unpack(">H", raw[3 + ip_len : 5 + ip_len])[0]
        key = raw[5 + ip_len : 5 + ip_len + 256]
        session = StringSession()
        session.set_dc(dc_id, ip, port)
        session.auth_key = AuthKey(key)
        return session
    except Exception as exc:
        raise ValueError("Invalid Telethon StringSession") from exc
