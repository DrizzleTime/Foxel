from asyncio import sleep
from contextlib import aclosing
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Tuple, AsyncIterator
import aiofiles.tempfile
import httpx
from fastapi.responses import StreamingResponse, Response
from fastapi import HTTPException
from models import StorageAdapter
from api.response import cursor_page

MS_GRAPH_URL = "https://graph.microsoft.com/v1.0"
MS_OAUTH_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
# Graph upload session fragments (except the final one) must be multiples of
# 320 KiB and smaller than 60 MiB. Use the recommended 10 MiB fragment size.
UPLOAD_PART_SIZE = 10 * 1024 * 1024
UPLOAD_ATTEMPTS = 4


class OneDriveAdapter:
    """OneDrive 存储适配器"""

    def __init__(self, record: StorageAdapter):
        self.record = record
        cfg = record.config
        self.client_id = cfg.get("client_id")
        self.client_secret = cfg.get("client_secret")
        self.refresh_token = cfg.get("refresh_token")
        self.root = cfg.get("root", "/").strip("/")
        self.enable_redirect_307 = bool(cfg.get("enable_direct_download_307"))

        if not all([self.client_id, self.client_secret, self.refresh_token]):
            raise ValueError(
                "OneDrive 适配器需要 client_id, client_secret, 和 refresh_token")

        self._access_token: str | None = None
        self._token_expiry: datetime | None = None

    def get_effective_root(self, sub_path: str | None) -> str:
        """
        获取有效根路径。
        :param sub_path: 子路径。
        :return: 完整的有效路径。
        """
        if sub_path:
            return f"/{self.root.strip('/')}/{sub_path.strip('/')}".strip()
        return f"/{self.root.strip('/')}".strip()

    def _get_api_path(self, rel_path: str) -> str:
        """
        将用户可见的相对路径转换为 Graph API 路径段。
        :param rel_path: 相对路径。
        :return: Graph API 路径段。
        """
        full_path = self.get_effective_root(rel_path).strip('/')
        if not full_path:
            return ""
        return f":/{full_path}"

    async def _get_access_token(self) -> str:
        """
        获取或刷新 access token。
        :return: access token。
        """
        if self._access_token and self._token_expiry and datetime.now(timezone.utc) < self._token_expiry:
            return self._access_token

        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": self.refresh_token,
            "grant_type": "refresh_token",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(MS_OAUTH_URL, data=data)
            resp.raise_for_status()
            token_data = resp.json()
            self._access_token = token_data["access_token"]
            self._token_expiry = datetime.now(
                timezone.utc) + timedelta(seconds=token_data["expires_in"] - 300)
            return self._access_token

    async def _request(self, method: str, api_path_segment: str | None = None, *, full_url: str | None = None, **kwargs):
        """
        向 Microsoft Graph API 发送请求。
        :param method: HTTP 方法。
        :param api_path_segment: API 路径段 (与 full_url 互斥)。
        :param full_url: 完整的请求 URL (与 api_path_segment 互斥)。
        :param kwargs: 其他请求参数。
        :return: 响应对象。
        """
        if not ((api_path_segment is not None) ^ (full_url is not None)):
            raise ValueError("必须提供 api_path_segment 或 full_url 中的一个，且仅一个")

        token = await self._get_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        if "headers" in kwargs:
            headers.update(kwargs.pop("headers"))

        url = full_url if full_url else f"{MS_GRAPH_URL}/me/drive/root{api_path_segment}"
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.request(method, url, headers=headers, **kwargs)
            if resp.status_code == 401:
                self._access_token = None
                token = await self._get_access_token()
                headers["Authorization"] = f"Bearer {token}"
                resp = await client.request(method, url, headers=headers, **kwargs)
            return resp

    def _format_item(self, item: Dict) -> Dict:
        """
        将 Graph API 返回的 item 格式化为统一的格式。
        :param item: Graph API 返回的 item 字典。
        :return: 格式化后的字典。
        """
        is_dir = "folder" in item
        return {
            "name": item["name"],
            "is_dir": is_dir,
            "size": 0 if is_dir else item.get("size", 0),
            "mtime": int(datetime.fromisoformat(item["lastModifiedDateTime"].replace("Z", "+00:00")).timestamp()),
            "type": "dir" if is_dir else "file",
        }

    async def list_dir(
        self,
        root: str,
        rel: str,
        page_num: int = 1,
        page_size: int = 50,
        sort_by: str = "name",
        sort_order: str = "asc",
        cursor: str | None = None,
    ):
        """
        列出目录内容。
        Graph API 不提供目录总数，使用 nextLink 游标分页。
        :param root: 根路径 (在此适配器中未使用，通过配置的 root 确定)。
        :param rel: 相对路径。
        :param page_num: 页码。
        :param page_size: 每页大小。
        :param sort_by: 排序字段
        :param sort_order: 排序顺序
        :param cursor: Graph nextLink。
        :return: 游标分页结果。
        """
        if cursor:
            resp = await self._request("GET", full_url=cursor)
        else:
            api_path = self._get_api_path(rel)
            children_path = f"{api_path}:/children" if api_path else "/children"
            resp = await self._request("GET", api_path_segment=children_path, params={"$top": page_size})

        if resp.status_code == 404:
            return cursor_page([], page_size, cursor=cursor)
        resp.raise_for_status()

        try:
            data = resp.json()
        except Exception as e:
            raise IOError(f"解析 Graph API 响应失败: {e}") from e

        formatted_items = [self._format_item(item) for item in data.get("value", [])]
        return cursor_page(
            formatted_items,
            page_size,
            cursor=cursor,
            next_cursor=data.get("@odata.nextLink"),
        )

    async def read_file(self, root: str, rel: str) -> bytes:
        """
        读取文件内容。
        :param root: 根路径。
        :param rel: 相对路径。
        :return: 文件内容的字节流。
        """
        api_path = self._get_api_path(rel)
        if not api_path:
            raise IsADirectoryError("不能将根目录作为文件读取")

        # Graph answers GET :/content with 302. The file bytes are at Location,
        # a short-lived pre-authenticated URL. Do not send the Graph bearer
        # token there; the download host rejects it.
        resp = await self._request("GET", api_path_segment=f"{api_path}:/content")
        if resp.status_code == 404:
            raise FileNotFoundError(rel)
        if resp.has_redirect_location:
            location = httpx.URL(resp.url).join(resp.headers["Location"])
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                resp = await client.get(location)
        resp.raise_for_status()
        return resp.content

    async def write_file(self, root: str, rel: str, data: bytes):
        """
        写入文件。
        :param root: 根路径。
        :param rel: 相对路径。
        :param data: 文件内容的字节流。
        """
        api_path = self._get_api_path(rel)
        if not api_path:
            raise ValueError("不能直接写入根路径")
        if len(data) > UPLOAD_PART_SIZE:
            async def chunks():
                yield data

            await self.write_file_stream(root, rel, chunks(), total_size=len(data))
            return
        resp = await self._request("PUT", api_path_segment=f"{api_path}:/content", content=data)
        resp.raise_for_status()

    @staticmethod
    async def _upload_parts(data_iter: AsyncIterator[bytes], total_size: int):
        """Coalesce input chunks without buffering the whole file.

        Hold the final fragment until EOF so an incorrect size cannot commit
        a truncated file or silently discard trailing data.
        """
        pending = bytearray()
        received = sent = 0
        async for chunk in data_iter:
            received += len(chunk)
            if received > total_size:
                raise ValueError("OneDrive upload: stream exceeds declared file size")
            remaining = memoryview(chunk)
            while remaining:
                take = min(UPLOAD_PART_SIZE - len(pending), len(remaining))
                pending.extend(remaining[:take])
                remaining = remaining[take:]
                if len(pending) == UPLOAD_PART_SIZE and sent + len(pending) < total_size:
                    part = bytes(pending)
                    sent += len(part)
                    pending.clear()
                    yield part
        if received != total_size:
            raise ValueError("OneDrive upload: stream ended before declared file size")
        if pending:
            yield bytes(pending)

    @staticmethod
    def _next_upload_offset(response: httpx.Response) -> int:
        ranges = response.json().get("nextExpectedRanges", [])
        if not ranges:
            raise IOError("OneDrive upload session did not report the next range")
        return min(int(value.split("-", 1)[0]) for value in ranges)

    async def _upload_fragment(self, client, upload_url: str, part: bytes, offset: int, total_size: int) -> int:
        """Retry only the in-memory fragment, never re-read the source stream."""
        next_offset = offset + len(part)
        headers = {
            "Content-Length": str(len(part)),
            "Content-Range": f"bytes {offset}-{next_offset - 1}/{total_size}",
        }
        failure = "connection interrupted"
        for attempt in range(UPLOAD_ATTEMPTS):
            delay = 2 ** attempt
            try:
                resp = await client.put(upload_url, content=part, headers=headers)
                if resp.status_code in (200, 201):
                    if next_offset != total_size or resp.json().get("size") != total_size:
                        raise IOError("OneDrive returned an unexpected completed file size")
                    return next_offset
                if resp.status_code == 202:
                    if next_offset >= total_size or self._next_upload_offset(resp) != next_offset:
                        raise IOError("OneDrive upload session returned an unexpected next range")
                    return next_offset
                if resp.status_code == 416:
                    # The previous attempt may have succeeded before the connection dropped.
                    status = await client.get(upload_url)
                    if status.status_code == 200:
                        expected = self._next_upload_offset(status)
                        if expected == next_offset and next_offset < total_size:
                            return next_offset
                        if expected != offset:
                            raise IOError("OneDrive upload session cannot resume at the requested range")
                    elif status.status_code not in (429, 500, 502, 503, 504):
                        raise IOError(f"OneDrive upload session status failed (HTTP {status.status_code})")
                elif resp.status_code == 429 or resp.status_code >= 500:
                    retry_after = resp.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        delay = max(delay, min(int(retry_after), 120))
                else:
                    # Do not attach the pre-authorized session URL to a public error.
                    raise IOError(f"OneDrive upload fragment failed (HTTP {resp.status_code})")
                failure = f"HTTP {resp.status_code}"
            except httpx.TransportError as exc:
                failure = type(exc).__name__
            if attempt + 1 < UPLOAD_ATTEMPTS:
                await sleep(delay)
        raise IOError(f"OneDrive upload fragment failed after retries ({failure})")

    async def write_file_stream(
        self, root: str, rel: str, data_iter: AsyncIterator[bytes], *,
        total_size: int | None = None, overwrite: bool = True,
    ):
        """Stream known-size files via an upload session without local staging."""
        api_path = self._get_api_path(rel)
        if not api_path:
            raise ValueError("不能直接写入根路径")

        if total_size is None:
            # Graph needs the full size before the first range. Only unknown-size
            # streams are staged; small ones remain in memory.
            async with aiofiles.tempfile.SpooledTemporaryFile(max_size=UPLOAD_PART_SIZE) as staged:
                size = 0
                async for chunk in data_iter:
                    await staged.write(chunk)
                    size += len(chunk)
                await staged.seek(0)

                async def staged_chunks():
                    while chunk := await staged.read(UPLOAD_PART_SIZE):
                        yield chunk

                return await self.write_file_stream(root, rel, staged_chunks(), total_size=size, overwrite=overwrite)
        if total_size < 0:
            raise ValueError("OneDrive upload: invalid file size")

        async with aclosing(self._upload_parts(data_iter, total_size)) as parts:
            if total_size <= UPLOAD_PART_SIZE:
                data = await anext(parts, b"")
                resp = await self._request("PUT", api_path_segment=f"{api_path}:/content", content=data)
                resp.raise_for_status()
                if resp.json().get("size") != total_size:
                    raise IOError("OneDrive returned an unexpected completed file size")
                return total_size

            session = await self._request(
                "POST", api_path_segment=f"{api_path}:/createUploadSession",
                json={"item": {"@microsoft.graph.conflictBehavior": "replace" if overwrite else "fail"}},
            )
            session.raise_for_status()
            upload_url = session.json().get("uploadUrl")
            if not upload_url:
                raise IOError("OneDrive did not return an upload session URL")

            offset = 0
            # The upload URL is already authorized; never send the Graph bearer token.
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=20.0)) as client:
                try:
                    async for part in parts:
                        offset = await self._upload_fragment(client, upload_url, part, offset, total_size)
                    if offset != total_size:
                        raise IOError("OneDrive upload session did not complete")
                    return offset
                finally:
                    if offset != total_size:
                        try:
                            await client.delete(upload_url, timeout=10.0)
                        except Exception:
                            pass  # Best effort; the session will expire automatically.

    async def mkdir(self, root: str, rel: str):
        """
        创建目录。
        :param root: 根路径。
        :param rel: 相对路径。
        """
        parent_path_str, new_dir_name = rel.rstrip(
            '/').rsplit('/', 1) if '/' in rel.rstrip('/') else ('', rel)
        parent_api_path = self._get_api_path(parent_path_str)

        children_path = f"{parent_api_path}:/children" if parent_api_path else "/children"

        payload = {
            "name": new_dir_name,
            "folder": {},
            "@microsoft.graph.conflictBehavior": "fail"  # 如果已存在则失败
        }
        resp = await self._request("POST", api_path_segment=children_path, json=payload)
        resp.raise_for_status()

    async def delete(self, root: str, rel: str):
        """
        删除文件或目录。
        :param root: 根路径。
        :param rel: 相对路径。
        """
        api_path = self._get_api_path(rel)
        if not api_path:
            raise ValueError("不能删除根目录")

        resp = await self._request("DELETE", api_path_segment=api_path)
        if resp.status_code not in (204, 404):
            resp.raise_for_status()

    async def move(self, root: str, src_rel: str, dst_rel: str):
        """
        移动或重命名文件/目录。
        :param root: 根路径。
        :param src_rel: 源相对路径。
        :param dst_rel: 目标相对路径。
        """
        src_api_path = self._get_api_path(src_rel)
        if not src_api_path:
            raise ValueError("不能移动根目录")

        dst_parent_rel, dst_name = dst_rel.rstrip(
            '/').rsplit('/', 1) if '/' in dst_rel.rstrip('/') else ('', dst_rel)
        dst_parent_api_path = self._get_api_path(dst_parent_rel)

        # 获取父项目的 ID
        parent_resp = await self._request("GET", api_path_segment=dst_parent_api_path)
        parent_resp.raise_for_status()
        parent_id = parent_resp.json()["id"]

        payload = {
            "parentReference": {"id": parent_id},
            "name": dst_name
        }
        resp = await self._request("PATCH", api_path_segment=src_api_path, json=payload)
        resp.raise_for_status()

    async def rename(self, root: str, src_rel: str, dst_rel: str):
        """
        重命名文件或目录。
        在 Graph API 中，移动和重命名是同一个 PATCH 操作。
        """
        await self.move(root, src_rel, dst_rel)

    async def copy(self, root: str, src_rel: str, dst_rel: str, overwrite: bool = False):
        """
        复制文件或目录。
        :param root: 根路径。
        :param src_rel: 源相对路径。
        :param dst_rel: 目标相对路径。
        :param overwrite: 是否覆盖 (在此 API 中未直接使用)。
        """
        src_api_path = self._get_api_path(src_rel)
        if not src_api_path:
            raise ValueError("不能复制根目录")

        dst_parent_rel, dst_name = dst_rel.rstrip(
            '/').rsplit('/', 1) if '/' in dst_rel.rstrip('/') else ('', dst_rel)
        dst_parent_api_path = self._get_api_path(dst_parent_rel)

        parent_resp = await self._request("GET", api_path_segment=dst_parent_api_path)
        parent_resp.raise_for_status()
        parent_id = parent_resp.json()["id"]

        payload = {"parentReference": {"id": parent_id}, "name": dst_name}
        copy_path = f"{src_api_path}:/copy"
        resp = await self._request("POST", api_path_segment=copy_path, json=payload)
        resp.raise_for_status()

    async def stream_file(self, root: str, rel: str, range_header: str | None):
        """
        流式传输文件（支持范围请求）。
        :param root: 根路径。
        :param rel: 相对路径。
        :param range_header: HTTP Range 头。
        :return: FastAPI StreamingResponse 对象。
        """
        api_path = self._get_api_path(rel)
        if not api_path:
            raise IsADirectoryError("不能对目录进行流式传输")

        resp = await self._request("GET", api_path_segment=api_path)
        if resp.status_code == 404:
            raise FileNotFoundError(rel)
        resp.raise_for_status()
        item_data = resp.json()

        download_url = item_data.get("@microsoft.graph.downloadUrl")
        if not download_url:
            raise Exception("无法获取下载 URL")

        file_size = item_data.get("size", 0)
        content_type = item_data.get("file", {}).get(
            "mimeType", "application/octet-stream")

        start = 0
        end = file_size - 1
        status = 200
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": content_type,
            "Content-Disposition": f"inline; filename=\"{item_data.get('name')}\""
        }

        if range_header and range_header.startswith("bytes="):
            try:
                part = range_header.removeprefix("bytes=")
                s, e = part.split("-", 1)
                if s.strip():
                    start = int(s)
                if e.strip():
                    end = int(e)
                if start >= file_size:
                    raise HTTPException(416, "Requested Range Not Satisfiable")
                if end >= file_size:
                    end = file_size - 1
                status = 206
            except ValueError:
                raise HTTPException(400, "Invalid Range header")

            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(end - start + 1)
        else:
            headers["Content-Length"] = str(file_size)

        async def file_iterator():
            nonlocal start, end
            async with httpx.AsyncClient(timeout=60.0) as client:
                req_headers = {'Range': f'bytes={start}-{end}'}
                async with client.stream("GET", download_url, headers=req_headers) as stream_resp:
                    stream_resp.raise_for_status()
                    async for chunk in stream_resp.aiter_bytes():
                        yield chunk

        return StreamingResponse(file_iterator(), status_code=status, headers=headers, media_type=content_type)

    async def get_direct_download_response(self, root: str, rel: str):
        if not self.enable_redirect_307:
            return None

        api_path = self._get_api_path(rel)
        if not api_path:
            raise IsADirectoryError("不能对目录进行直链重定向")

        resp = await self._request("GET", api_path_segment=api_path)
        if resp.status_code == 404:
            raise FileNotFoundError(rel)
        resp.raise_for_status()

        item_data = resp.json()
        download_url = item_data.get("@microsoft.graph.downloadUrl")
        if not download_url:
            return None

        return Response(status_code=307, headers={"Location": download_url})

    async def get_thumbnail(self, root: str, rel: str, size: str = "medium"):
        """
        获取文件的缩略图。
        :param root: 根路径。
        :param rel: 相对路径。
        :param size: 缩略图大小 (large, medium, small)。
        :return: 缩略图内容的字节流，或在不支持时返回 None。
        """
        api_path = self._get_api_path(rel)
        if not api_path:
            return None

        thumb_path = f"{api_path}:/thumbnails/0/{size}"

        try:
            resp = await self._request("GET", api_path_segment=thumb_path)
            if resp.status_code == 200:
                thumb_data = resp.json()
                async with httpx.AsyncClient(timeout=30.0) as client:
                    thumb_resp = await client.get(thumb_data['url'])
                    thumb_resp.raise_for_status()
                    return thumb_resp.content
            elif resp.status_code == 404:
                return None
            else:
                resp.raise_for_status()
        except Exception:
            return None

    async def stat_file(self, root: str, rel: str):
        """
        获取文件或目录的元数据。
        :param root: 根路径。
        :param rel: 相对路径。
        :return: 格式化后的文件/目录信息。
        """
        api_path = self._get_api_path(rel)
        resp = await self._request("GET", api_path_segment=api_path)
        if resp.status_code == 404:
            raise FileNotFoundError(rel)
        resp.raise_for_status()
        return self._format_item(resp.json())

    async def get_usage(self, root: str):
        resp = await self._request("GET", full_url=f"{MS_GRAPH_URL}/me/drive?$select=quota")
        resp.raise_for_status()
        quota = (resp.json() or {}).get("quota") or {}
        used = quota.get("used")
        total = quota.get("total")
        remaining = quota.get("remaining")
        return {
            "used_bytes": int(used) if used is not None else None,
            "total_bytes": int(total) if total is not None else None,
            "free_bytes": int(remaining) if remaining is not None else None,
            "source": "onedrive",
            "scope": "drive",
        }


ADAPTER_TYPE = "onedrive"

CONFIG_SCHEMA = [
    {"key": "client_id", "label": "Client ID", "type": "string", "required": True},
    {"key": "client_secret", "label": "Client Secret",
        "type": "password", "required": True},
    {"key": "refresh_token", "label": "Refresh Token", "type": "password",
        "required": True, "help_text": "可以通过运行 'python -m domain.adapters.providers.onedrive' 获取"},
    {"key": "root", "label": "根目录 (Root Path)", "type": "string",
     "required": False, "placeholder": "默认为根目录 /"},
    {"key": "enable_direct_download_307", "label": "Enable 307 redirect download", "type": "boolean", "default": False},
]


def ADAPTER_FACTORY(rec): return OneDriveAdapter(rec)
