import hashlib
import io
import logging
from typing import Any, Dict, List, Optional

from aiogram import Bot
from aiogram.types import BufferedInputFile, Message

from src.config import Settings
from src.database import Database
from src.max_client import MAXClient

logger = logging.getLogger(__name__)


class BridgeManager:
    """Orchestrates message conversion, transfer, auditing, and pairing between Telegram and MAX."""

    def __init__(
        self,
        db: Database,
        tg_bot: Bot,
        max_client: MAXClient,
        settings: Settings,
    ):
        self.db = db
        self.tg_bot = tg_bot
        self.max_client = max_client
        self.settings = settings

    async def notify_admin(self, text: str, reply_markup: Any = None) -> None:
        """Send operational alert to bot owner in Telegram."""
        if not self.settings.owner_tg_id:
            return
        try:
            await self.tg_bot.send_message(
                chat_id=self.settings.owner_tg_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.error("Failed to notify admin %d: %s", self.settings.owner_tg_id, e)

    @staticmethod
    def calculate_sha256(data: bytes) -> str:
        """Calculate cryptographic hash for audit records."""
        return hashlib.sha256(data).hexdigest()

    # ── Telegram -> MAX Forwarding ──────────────────────────────────────────

    async def handle_tg_message(self, message: Message) -> None:
        """Process incoming Telegram message and relay to paired MAX account."""
        tg_user_id = message.from_user.id if message.from_user else 0
        if not tg_user_id:
            return

        pairing = await self.db.get_pairing_by_tg(tg_user_id)
        if not pairing:
            await message.reply(
                "⚠️ Вы ещё не сопрягли бота с MAX.ru.\n"
                "Отправьте /start чтобы получить код сопряжения или привязать аккаунт."
            )
            return

        status = pairing.get("status", "active")
        if status == "pending_approval":
            await message.reply("⏳ Ваше сопряжение ожидает подтверждения администратором.")
            return
        if status == "blocked":
            await message.reply("⛔ Сопряжение заблокировано администратором.")
            return

        max_user_id = pairing["max_user_id"]

        # 1. Forward origin prefix
        forward_prefix = ""
        if message.forward_origin:
            origin = message.forward_origin
            if origin.type == "user" and getattr(origin, "sender_user", None):
                forward_prefix = f"[Переслано от: {origin.sender_user.full_name}]\n\n"
            elif origin.type == "channel" and getattr(origin, "chat", None):
                forward_prefix = f"[Переслано из канала: {origin.chat.title}]\n\n"
            elif origin.type == "chat" and getattr(origin, "sender_chat", None):
                forward_prefix = f"[Переслано из: {origin.sender_chat.title}]\n\n"
            else:
                forward_prefix = "[Пересланное сообщение]\n\n"

        # 2. Text message
        if message.text:
            content = f"{forward_prefix}{message.text}"
            await self.max_client.send_message(user_id=max_user_id, text=content)
            await self.db.record_stat(tg_user_id, max_user_id, direction="tg_to_max", is_file=False)
            await self.db.record_audit("tg_to_max", tg_user_id, max_user_id, event_type="text")
            return

        # 3. Single Photo
        if message.photo:
            best_photo = message.photo[-1]
            if best_photo.file_size and best_photo.file_size > self.settings.max_file_size_bytes:
                await message.reply(f"⚠️ Фото превышает лимит {self.settings.max_file_size_mb} МБ.")
                return

            file_info = await self.tg_bot.get_file(best_photo.file_id)
            if not file_info.file_path:
                return

            photo_stream = io.BytesIO()
            await self.tg_bot.download_file(file_info.file_path, destination=photo_stream)
            raw_bytes = photo_stream.getvalue()
            sha256 = self.calculate_sha256(raw_bytes)

            token = await self.max_client.upload_image(raw_bytes, filename="photo.jpg")
            caption = f"{forward_prefix}{message.caption}" if message.caption else (forward_prefix.strip() or "")
            await self.max_client.send_message(
                user_id=max_user_id,
                text=caption,
                attachments=[{"type": "image", "payload": {"token": token}}],
            )
            await self.db.record_stat(
                tg_user_id, max_user_id, direction="tg_to_max", is_file=True, file_size=len(raw_bytes)
            )
            await self.db.record_audit(
                "tg_to_max", tg_user_id, max_user_id, event_type="photo", file_sha256=sha256, file_size=len(raw_bytes)
            )
            return

        # 4. Document / File
        if message.document:
            doc = message.document
            if doc.file_size and doc.file_size > self.settings.max_file_size_bytes:
                await message.reply(f"⚠️ Файл превышает лимит {self.settings.max_file_size_mb} МБ.")
                return

            file_info = await self.tg_bot.get_file(doc.file_id)
            if not file_info.file_path:
                return

            doc_stream = io.BytesIO()
            await self.tg_bot.download_file(file_info.file_path, destination=doc_stream)
            raw_bytes = doc_stream.getvalue()
            sha256 = self.calculate_sha256(raw_bytes)
            filename = doc.file_name or "document.bin"

            token = await self.max_client.upload_file(
                raw_bytes, filename=filename, content_type=doc.mime_type or "application/octet-stream"
            )
            caption = f"{forward_prefix}{message.caption}" if message.caption else (forward_prefix.strip() or "")
            await self.max_client.send_message(
                user_id=max_user_id,
                text=caption,
                attachments=[{"type": "file", "payload": {"token": token, "name": filename}}],
            )
            await self.db.record_stat(
                tg_user_id, max_user_id, direction="tg_to_max", is_file=True, file_size=len(raw_bytes)
            )
            await self.db.record_audit(
                "tg_to_max",
                tg_user_id,
                max_user_id,
                event_type="document",
                file_sha256=sha256,
                file_size=len(raw_bytes),
            )
            return

        # 5. Voice message
        if message.voice:
            voice = message.voice
            file_info = await self.tg_bot.get_file(voice.file_id)
            if file_info.file_path:
                v_stream = io.BytesIO()
                await self.tg_bot.download_file(file_info.file_path, destination=v_stream)
                raw_bytes = v_stream.getvalue()
                sha256 = self.calculate_sha256(raw_bytes)
                token = await self.max_client.upload_media("audio", raw_bytes, "voice.ogg", "audio/ogg")
                await self.max_client.send_message(
                    user_id=max_user_id,
                    text=forward_prefix.strip(),
                    attachments=[{"type": "audio", "payload": {"token": token}}],
                )
                await self.db.record_stat(
                    tg_user_id, max_user_id, direction="tg_to_max", is_file=True, file_size=len(raw_bytes)
                )
                await self.db.record_audit(
                    "tg_to_max",
                    tg_user_id,
                    max_user_id,
                    event_type="voice",
                    file_sha256=sha256,
                    file_size=len(raw_bytes),
                )
                return

        # 6. Video
        if message.video:
            video = message.video
            if video.file_size and video.file_size > self.settings.max_file_size_bytes:
                await message.reply(f"⚠️ Видео превышает лимит {self.settings.max_file_size_mb} МБ.")
                return

            file_info = await self.tg_bot.get_file(video.file_id)
            if file_info.file_path:
                v_stream = io.BytesIO()
                await self.tg_bot.download_file(file_info.file_path, destination=v_stream)
                raw_bytes = v_stream.getvalue()
                sha256 = self.calculate_sha256(raw_bytes)
                token = await self.max_client.upload_media("video", raw_bytes, "video.mp4", "video/mp4")
                caption = f"{forward_prefix}{message.caption}" if message.caption else (forward_prefix.strip() or "")
                await self.max_client.send_message(
                    user_id=max_user_id,
                    text=caption,
                    attachments=[{"type": "video", "payload": {"token": token}}],
                )
                await self.db.record_stat(
                    tg_user_id, max_user_id, direction="tg_to_max", is_file=True, file_size=len(raw_bytes)
                )
                await self.db.record_audit(
                    "tg_to_max",
                    tg_user_id,
                    max_user_id,
                    event_type="video",
                    file_sha256=sha256,
                    file_size=len(raw_bytes),
                )
                return

    async def handle_tg_media_group(self, messages: List[Message]) -> None:
        """Process collected album of photos/videos from Telegram."""
        if not messages:
            return

        first_msg = messages[0]
        tg_user_id = first_msg.from_user.id if first_msg.from_user else 0
        if not tg_user_id:
            return

        pairing = await self.db.get_pairing_by_tg(tg_user_id)
        if not pairing or pairing.get("status") != "active":
            return

        max_user_id = pairing["max_user_id"]
        attachments = []
        total_size = 0
        last_sha = None

        caption = ""
        for m in messages:
            if m.caption:
                caption = m.caption
                break

        for m in messages:
            if m.photo:
                best_photo = m.photo[-1]
                if best_photo.file_size and best_photo.file_size <= self.settings.max_file_size_bytes:
                    file_info = await self.tg_bot.get_file(best_photo.file_id)
                    if file_info.file_path:
                        stream = io.BytesIO()
                        await self.tg_bot.download_file(file_info.file_path, destination=stream)
                        raw = stream.getvalue()
                        last_sha = self.calculate_sha256(raw)
                        total_size += len(raw)
                        token = await self.max_client.upload_image(raw, filename="album.jpg")
                        attachments.append({"type": "image", "payload": {"token": token}})

        if attachments:
            # MAX can receive attachments bundled in one message
            await self.max_client.send_message(
                user_id=max_user_id,
                text=caption,
                attachments=attachments,
            )
            await self.db.record_stat(
                tg_user_id, max_user_id, direction="tg_to_max", is_file=True, file_size=total_size
            )
            await self.db.record_audit(
                "tg_to_max",
                tg_user_id,
                max_user_id,
                event_type="media_group",
                file_sha256=last_sha,
                file_size=total_size,
                item_count=len(attachments),
            )

    # ── MAX -> Telegram Forwarding ──────────────────────────────────────────

    async def handle_max_message(self, max_message: Dict[str, Any]) -> None:
        """Process incoming MAX message and relay to paired Telegram account."""
        sender = max_message.get("sender") or {}
        max_user_id = sender.get("user_id")
        if not max_user_id:
            return

        body = max_message.get("body") or {}
        text = body.get("text") or ""

        # Check for commands first (/start, /pair, etc.)
        if text.startswith("/"):
            return

        pairing = await self.db.get_pairing_by_max(max_user_id)
        if not pairing:
            await self.max_client.send_message(
                user_id=max_user_id,
                text="⚠️ Вы ещё не сопрягли бота с Telegram.\nОтправьте /start чтобы получить код сопряжения.",
            )
            return

        status = pairing.get("status", "active")
        if status == "pending_approval":
            await self.max_client.send_message(
                user_id=max_user_id,
                text="⏳ Ваше сопряжение ожидает подтверждения администратором в Telegram.",
            )
            return
        if status == "blocked":
            await self.max_client.send_message(
                user_id=max_user_id,
                text="⛔ Сопряжение заблокировано администратором.",
            )
            return

        tg_user_id = pairing["tg_user_id"]
        attachments = body.get("attachments") or []

        # Forward prefix from MAX sender
        sender_name = sender.get("name") or sender.get("first_name") or "Пользователь MAX"
        fwd_header = f"💬 [MAX: {sender_name}]:\n"

        # 1. If text only
        if text and not attachments:
            await self.tg_bot.send_message(chat_id=tg_user_id, text=f"{fwd_header}{text}")
            await self.db.record_stat(tg_user_id, max_user_id, direction="max_to_tg", is_file=False)
            await self.db.record_audit("max_to_tg", max_user_id, tg_user_id, event_type="text")
            return

        # 2. Attachments
        for att in attachments:
            att_type = att.get("type")
            payload = att.get("payload") or {}
            url = payload.get("url")
            token = payload.get("token")

            if not url:
                continue

            try:
                raw_bytes = await self.max_client.download_file(url, token=token)
            except Exception as e:
                logger.error("Failed to download MAX attachment from %s: %s", url, e)
                continue

            if len(raw_bytes) > self.settings.max_file_size_bytes:
                await self.tg_bot.send_message(
                    chat_id=tg_user_id,
                    text=f"⚠️ Получен файл из MAX, но он превышает лимит {self.settings.max_file_size_mb} МБ.",
                )
                continue

            sha256 = self.calculate_sha256(raw_bytes)
            caption_text = f"{fwd_header}{text}" if text else fwd_header.strip()

            if att_type == "image":
                input_file = BufferedInputFile(raw_bytes, filename="max_photo.jpg")
                await self.tg_bot.send_photo(chat_id=tg_user_id, photo=input_file, caption=caption_text)
                await self.db.record_stat(
                    tg_user_id, max_user_id, direction="max_to_tg", is_file=True, file_size=len(raw_bytes)
                )
                await self.db.record_audit(
                    "max_to_tg",
                    max_user_id,
                    tg_user_id,
                    event_type="photo",
                    file_sha256=sha256,
                    file_size=len(raw_bytes),
                )
            elif att_type in ("audio", "voice"):
                input_file = BufferedInputFile(raw_bytes, filename="max_audio.ogg")
                await self.tg_bot.send_voice(chat_id=tg_user_id, voice=input_file, caption=caption_text)
                await self.db.record_stat(
                    tg_user_id, max_user_id, direction="max_to_tg", is_file=True, file_size=len(raw_bytes)
                )
                await self.db.record_audit(
                    "max_to_tg",
                    max_user_id,
                    tg_user_id,
                    event_type="audio",
                    file_sha256=sha256,
                    file_size=len(raw_bytes),
                )
            elif att_type == "video":
                input_file = BufferedInputFile(raw_bytes, filename="max_video.mp4")
                await self.tg_bot.send_video(chat_id=tg_user_id, video=input_file, caption=caption_text)
                await self.db.record_stat(
                    tg_user_id, max_user_id, direction="max_to_tg", is_file=True, file_size=len(raw_bytes)
                )
                await self.db.record_audit(
                    "max_to_tg",
                    max_user_id,
                    tg_user_id,
                    event_type="video",
                    file_sha256=sha256,
                    file_size=len(raw_bytes),
                )
            else:
                # Generic document / file
                doc_name = payload.get("name") or "file.bin"
                input_file = BufferedInputFile(raw_bytes, filename=doc_name)
                await self.tg_bot.send_document(chat_id=tg_user_id, document=input_file, caption=caption_text)
                await self.db.record_stat(
                    tg_user_id, max_user_id, direction="max_to_tg", is_file=True, file_size=len(raw_bytes)
                )
                await self.db.record_audit(
                    "max_to_tg",
                    max_user_id,
                    tg_user_id,
                    event_type="document",
                    file_sha256=sha256,
                    file_size=len(raw_bytes),
                )
            # Avoid repeating text caption for subsequent attachments
            text = ""
