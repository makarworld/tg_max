import asyncio
import logging
from typing import Any, Dict, List, Optional

import aiohttp

logger = logging.getLogger(__name__)


class MAXApiError(Exception):
    """Exception raised for errors in MAX Bot API communication."""

    def __init__(self, code: str, message: str, status_code: int = 0):
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(f"[MAX API Error {status_code}] {code}: {message}")


class MAXClient:
    """Async HTTP client for MAX Messenger Bot API (https://dev.max.ru/docs-api)."""

    def __init__(
        self,
        token: str,
        base_url: str = "https://platform-api2.max.ru",
        timeout: int = 35,
    ):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: Optional[aiohttp.ClientSession] = None

    async def get_session(self) -> aiohttp.ClientSession:
        """Get or initialize active aiohttp ClientSession."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "Authorization": self.token,
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        return self._session

    async def close(self) -> None:
        """Close client session."""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Send JSON request to MAX Bot API with retry on 429 rate limit."""
        session = await self.get_session()
        url = f"{self.base_url}{path}"

        for attempt in range(3):
            try:
                async with session.request(method, url, params=params, json=data) as resp:
                    if resp.status == 429:
                        retry_after = int(resp.headers.get("Retry-After", 2))
                        logger.warning("MAX API 429 rate limit, sleeping %d s (attempt %d)", retry_after, attempt + 1)
                        await asyncio.sleep(retry_after)
                        continue

                    body = await resp.json(content_type=None)
                    if resp.status >= 400:
                        code = body.get("code", "unknown") if isinstance(body, dict) else str(resp.status)
                        msg = body.get("message", "API request failed") if isinstance(body, dict) else str(body)
                        raise MAXApiError(code=code, message=msg, status_code=resp.status)
                    return body if isinstance(body, dict) else {"data": body}
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                if attempt == 2:
                    raise MAXApiError("network_error", str(err), 0) from err
                await asyncio.sleep(1)

        raise MAXApiError("rate_limit_exceeded", "Max retries reached on 429", 429)

    # ── Bot profile & Commands ───────────────────────────────────────────────

    async def get_me(self) -> Dict[str, Any]:
        """GET /me — retrieve information about current bot."""
        return await self.request("GET", "/me")

    async def set_commands(self, commands: List[Dict[str, str]]) -> Dict[str, Any]:
        """PATCH /me/commands — register bot command menu."""
        sanitized = []
        for cmd in commands[:32]:
            name = str(cmd.get("name", "")).strip().lower()
            desc = str(cmd.get("description", ""))[:128]
            if name:
                sanitized.append({"name": name, "description": desc})
        return await self.request("PATCH", "/me/commands", data={"commands": sanitized})

    # ── Messages ─────────────────────────────────────────────────────────────

    async def send_message(
        self,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        text: str = "",
        attachments: Optional[List[Dict[str, Any]]] = None,
        reply_to: Optional[str] = None,
    ) -> Dict[str, Any]:
        """POST /messages — send a message to a user or group chat."""
        params: Dict[str, Any] = {}
        if chat_id is not None:
            params["chat_id"] = chat_id
        if user_id is not None:
            params["user_id"] = user_id

        if not params:
            raise ValueError("Either chat_id or user_id must be provided to send_message")

        payload: Dict[str, Any] = {}
        if text:
            payload["text"] = text
        if attachments:
            payload["attachments"] = attachments
        if reply_to:
            payload["reply_to"] = reply_to

        return await self.request("POST", "/messages", params=params, data=payload)

    # ── Uploads & Downloads ──────────────────────────────────────────────────

    async def _upload_to_cdn(
        self,
        upload_type: str,
        file_bytes: bytes,
        filename: str,
        content_type: str = "application/octet-stream",
    ) -> Dict[str, Any]:
        """Two-step file upload: request upload url, then stream multipart form data."""
        session = await self.get_session()
        init_url = f"{self.base_url}/uploads"

        # 1. Get CDN upload URL
        async with session.post(
            init_url,
            headers={"Authorization": self.token},
            params={"type": upload_type},
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400:
                raise MAXApiError(
                    body.get("code", "upload_init_failed"),
                    body.get("message", "Failed to get upload URL"),
                    resp.status,
                )
            cdn_url = body.get("url")
            init_token = body.get("token")

        if not cdn_url:
            raise MAXApiError("upload_error", "No CDN upload URL returned by MAX", 500)

        # 2. Upload file to CDN endpoint
        form = aiohttp.FormData()
        form.add_field("file", file_bytes, filename=filename, content_type=content_type)
        async with session.post(cdn_url, data=form) as cdn_resp:
            cdn_body = await cdn_resp.json(content_type=None)
            if cdn_resp.status >= 400:
                raise MAXApiError(
                    str(cdn_resp.status),
                    f"CDN upload failed: {str(cdn_body)[:200]}",
                    cdn_resp.status,
                )
            if isinstance(cdn_body, dict):
                if init_token and "token" not in cdn_body:
                    cdn_body["token"] = init_token
                return cdn_body
            return {"token": init_token or ""}

    async def upload_image(self, image_bytes: bytes, filename: str = "image.jpg") -> str:
        """Upload image to MAX CDN and return attachment token."""
        res = await self._upload_to_cdn("image", image_bytes, filename, content_type="image/jpeg")
        photos = res.get("photos") or {}
        if photos and isinstance(photos, dict):
            first_photo = next(iter(photos.values()))
            if isinstance(first_photo, dict) and "token" in first_photo:
                return str(first_photo["token"])
        if "token" in res:
            return str(res["token"])
        raise MAXApiError("upload_image_error", f"Could not find photo token in response: {res}", 500)

    async def upload_file(
        self,
        file_bytes: bytes,
        filename: str = "file.bin",
        content_type: str = "application/octet-stream",
    ) -> str:
        """Upload generic file/document and return attachment token."""
        res = await self._upload_to_cdn("file", file_bytes, filename, content_type=content_type)
        token = res.get("token") or res.get("attachment_id") or ""
        if not token:
            raise MAXApiError("upload_file_error", f"Could not find file token in response: {res}", 500)
        return str(token)

    async def upload_media(
        self,
        media_type: str,
        media_bytes: bytes,
        filename: str,
        content_type: str,
    ) -> str:
        """Upload video or audio to MAX CDN."""
        res = await self._upload_to_cdn(media_type, media_bytes, filename, content_type=content_type)
        token = res.get("token") or res.get("attachment_id") or ""
        return str(token)

    async def download_file(self, url: str, token: Optional[str] = None) -> bytes:
        """Download binary attachment from MAX CDN."""
        session = await self.get_session()
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        async with session.get(url, headers=headers) as resp:
            if resp.status >= 400:
                body = await resp.text()
                raise MAXApiError("download_failed", f"HTTP {resp.status}: {body[:200]}", resp.status)
            return await resp.read()

    # ── Long Polling ─────────────────────────────────────────────────────────

    async def get_updates(
        self,
        offset: Optional[int] = None,
        limit: int = 100,
        timeout: int = 25,
    ) -> List[Dict[str, Any]]:
        """GET /updates — retrieve pending events via Long Polling."""
        params: Dict[str, Any] = {"limit": limit, "timeout": timeout}
        if offset is not None:
            params["offset"] = offset

        res = await self.request("GET", "/updates", params=params)
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            return res.get("updates", []) or res.get("data", []) or []
        return []
