from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException

from domain.tasks import TaskProgress, TaskStatus, task_queue_service
from domain.virtual_fs import VirtualFSService

from .utils import extract_filename_from_http, normalize_vfs_path, sanitize_filename, split_filename

ProgressCallback = Callable[[int, int | None, float], Awaitable[None]]

STREAM_CHUNK_SIZE = 512 * 1024


@dataclass
class TransferOutcome:
    final_path: str
    filename: str
    size: int
    skipped: bool = False


class TransferEngine:
    """Streams files directly into Foxel VFS without local temporary files."""

    def __init__(self) -> None:
        self._alloc_lock = asyncio.Lock()
        self._reserved_paths: set[str] = set()

    async def ensure_directory(self, dest_dir: str, *, auto_create: bool = True) -> str:
        norm = normalize_vfs_path(dest_dir)
        try:
            if await VirtualFSService.path_is_directory(norm):
                return norm
            raise ValueError(f"Target path is not a directory: {norm}")
        except HTTPException as exc:
            if exc.status_code != 404:
                raise ValueError(exc.detail or f"Cannot access directory: {norm}") from exc

        if not auto_create:
            raise ValueError(f"Target directory does not exist: {norm}")

        try:
            adapter_model, rel = await VirtualFSService.resolve_adapter_by_path(norm)
        except HTTPException as exc:
            raise ValueError(exc.detail or f"No storage adapter mounted for path: {norm}") from exc

        mount_path = normalize_vfs_path(adapter_model.path)
        if not rel:
            return norm

        current = "" if mount_path == "/" else mount_path
        for segment in [s for s in rel.split("/") if s]:
            current = f"{current}/{segment}" if current else f"/{segment}"
            exists_as_dir = False
            try:
                exists_as_dir = await VirtualFSService.path_is_directory(current)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise ValueError(exc.detail or f"Cannot inspect directory: {current}") from exc
            if exists_as_dir:
                continue
            try:
                await VirtualFSService.make_dir(current)
            except Exception as exc:
                # Re-check in case another concurrent task created it first.
                try:
                    if await VirtualFSService.path_is_directory(current):
                        continue
                except Exception:
                    pass
                raise ValueError(f"Failed to create directory '{current}': {exc}") from exc
        return norm

    @staticmethod
    async def path_exists(full_path: str) -> bool:
        try:
            await VirtualFSService.stat_file(full_path)
            return True
        except FileNotFoundError:
            return False
        except HTTPException as exc:
            if exc.status_code == 404:
                return False
            raise

    async def allocate_destination(
        self,
        dest_dir: str,
        filename: str,
        *,
        conflict_strategy: str = "rename",
    ) -> tuple[str, str, bool]:
        """Returns (full_path, resolved_filename, skipped)."""
        norm_dir = normalize_vfs_path(dest_dir)
        safe_name = sanitize_filename(filename)
        base = "" if norm_dir == "/" else norm_dir

        async with self._alloc_lock:
            candidate = safe_name
            full_path = f"{base}/{candidate}" if base else f"/{candidate}"

            if conflict_strategy == "overwrite":
                self._reserved_paths.add(full_path)
                return full_path, candidate, False

            exists = full_path in self._reserved_paths or await self.path_exists(full_path)
            if not exists:
                self._reserved_paths.add(full_path)
                return full_path, candidate, False

            if conflict_strategy == "skip":
                return full_path, candidate, True

            stem, suffix = split_filename(safe_name)
            attempt = 0
            while True:
                attempt += 1
                if stem:
                    candidate = f"{stem} ({attempt}){suffix}"
                else:
                    candidate = f"file ({attempt}){suffix}" if suffix else f"file ({attempt})"
                full_path = f"{base}/{candidate}" if base else f"/{candidate}"
                if full_path not in self._reserved_paths and not await self.path_exists(full_path):
                    self._reserved_paths.add(full_path)
                    return full_path, candidate, False

    def release_destination(self, full_path: str) -> None:
        self._reserved_paths.discard(full_path)

    async def stream_to_vfs(
        self,
        *,
        task_id: str,
        dest_dir: str,
        filename: str,
        data_iter: AsyncIterator[bytes],
        total_size: int | None,
        conflict_strategy: str,
        auto_create_dir: bool,
        on_progress: ProgressCallback | None = None,
    ) -> TransferOutcome:
        ensured_dir = await self.ensure_directory(dest_dir, auto_create=auto_create_dir)
        target_path, resolved_name, skipped = await self.allocate_destination(
            ensured_dir,
            filename,
            conflict_strategy=conflict_strategy,
        )

        if skipped:
            await task_queue_service.update_progress(
                task_id,
                TaskProgress(
                    stage="completed",
                    percent=100.0,
                    bytes_total=total_size,
                    bytes_done=total_size or 0,
                    detail="Skipped (file already exists)",
                ),
            )
            await task_queue_service.update_meta(task_id, {"final_path": target_path, "filename": resolved_name, "skipped": True})
            return TransferOutcome(final_path=target_path, filename=resolved_name, size=total_size or 0, skipped=True)

        bytes_done = 0
        started_at = time.monotonic()
        last_queue_update = 0.0

        await task_queue_service.update_progress(
            task_id,
            TaskProgress(
                stage="transferring",
                percent=0.0 if total_size else None,
                bytes_total=total_size,
                bytes_done=0,
                detail=f"Transferring to {target_path}",
            ),
        )

        async def tracked_iter() -> AsyncIterator[bytes]:
            nonlocal bytes_done, last_queue_update
            async for chunk in data_iter:
                if not chunk:
                    continue
                bytes_done += len(chunk)
                now = time.monotonic()
                elapsed = max(0.001, now - started_at)
                speed = bytes_done / elapsed
                if now - last_queue_update >= 0.5:
                    last_queue_update = now
                    percent = (
                        min(100.0, round(bytes_done / total_size * 100, 2))
                        if total_size and total_size > 0
                        else None
                    )
                    await task_queue_service.update_progress(
                        task_id,
                        TaskProgress(
                            stage="transferring",
                            percent=percent,
                            bytes_total=total_size,
                            bytes_done=bytes_done,
                            detail=f"Transferring to {target_path}",
                        ),
                    )
                if on_progress is not None:
                    await on_progress(bytes_done, total_size, speed)
                yield chunk

        try:
            result = await VirtualFSService.write_file_stream(
                target_path,
                tracked_iter(),
                overwrite=(conflict_strategy == "overwrite"),
                total_size=total_size,
            )
            final_path = str(result.get("path") or target_path) if isinstance(result, dict) else target_path
            final_size = int(result.get("size") or bytes_done) if isinstance(result, dict) else bytes_done
            await task_queue_service.update_progress(
                task_id,
                TaskProgress(
                    stage="completed",
                    percent=100.0,
                    bytes_total=final_size or total_size,
                    bytes_done=final_size,
                    detail="Completed",
                ),
            )
            await task_queue_service.update_meta(task_id, {"final_path": final_path, "filename": resolved_name})
            return TransferOutcome(final_path=final_path, filename=resolved_name, size=final_size, skipped=False)
        finally:
            self.release_destination(target_path)

    async def download_url_to_vfs(
        self,
        *,
        task_id: str,
        url: str,
        dest_dir: str,
        conflict_strategy: str,
        auto_create_dir: bool,
        proxy_url: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> TransferOutcome:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError("URL must be a valid http:// or https:// address")

        timeout = httpx.Timeout(connect=30.0, read=120.0, write=120.0, pool=30.0)
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            proxy=proxy_url,
            trust_env=False,
        ) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    raise ValueError(f"HTTP {resp.status_code} while downloading URL")
                headers = {k: v for k, v in resp.headers.items()}
                filename = extract_filename_from_http(str(resp.url), headers)
                content_length = resp.headers.get("Content-Length")
                # HTTPX decodes compressed responses, while Content-Length
                # describes the encoded body. Only forward a reliable size.
                encoding = resp.headers.get("Content-Encoding", "identity").lower().strip()
                total_size = int(content_length) if content_length and content_length.isdigit() and encoding == "identity" else None

                async def url_chunks() -> AsyncIterator[bytes]:
                    async for chunk in resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                        if chunk:
                            yield chunk

                return await self.stream_to_vfs(
                    task_id=task_id,
                    dest_dir=dest_dir,
                    filename=filename,
                    data_iter=url_chunks(),
                    total_size=total_size,
                    conflict_strategy=conflict_strategy,
                    auto_create_dir=auto_create_dir,
                    on_progress=on_progress,
                )


def register_telegram_task(
    *,
    source: str,
    filename: str,
    dest_dir: str,
    chat_id: str,
    sender: str | None,
) -> str:
    task = task_queue_service.register_external_task(
        "telegram_transfer",
        {
            "source": source,
            "filename": filename,
            "dest_dir": dest_dir,
            "chat_id": chat_id,
            "sender": sender,
        },
        status=TaskStatus.PENDING,
        progress=TaskProgress(stage="preparing", percent=0.0, bytes_done=0, detail="Queued"),
    )
    return task.id


def mark_telegram_task_running(task_id: str) -> None:
    task = task_queue_service.get_task(task_id)
    if task:
        task.status = TaskStatus.RUNNING


def finish_telegram_task(
    task_id: str,
    *,
    success: bool,
    result: dict | None = None,
    error: str | None = None,
) -> None:
    task_queue_service.complete_external_task(
        task_id,
        status=TaskStatus.SUCCESS if success else TaskStatus.FAILED,
        result=result,
        error=error,
    )
