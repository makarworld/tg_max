import asyncio
import logging
from typing import Any, Dict, Optional

from src.bridge import BridgeManager
from src.config import Settings
from src.database import Database
from src.max_client import MAXApiError, MAXClient

logger = logging.getLogger(__name__)


class MAXBotRunner:
    """Long polling loop and update dispatcher for MAX Messenger."""

    def __init__(
        self,
        db: Database,
        max_client: MAXClient,
        bridge: BridgeManager,
        settings: Settings,
    ):
        self.db = db
        self.max_client = max_client
        self.bridge = bridge
        self.settings = settings
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        """Signal polling loop to terminate."""
        self._stop_event.set()

    async def start_polling(self) -> None:
        """Run continuous Long Polling loop."""
        logger.info("Starting MAX Messenger long polling...")
        offset: Optional[int] = None

        # Register bot commands menu in MAX
        try:
            await self.max_client.set_commands(
                [
                    {"name": "start", "description": "Начать работу / получить код сопряжения"},
                    {"name": "pair", "description": "Связать с Telegram: /pair КОД"},
                    {"name": "status", "description": "Статус подключения и статистика"},
                    {"name": "unpair", "description": "Разорвать связь с Telegram"},
                ]
            )
            logger.info("MAX bot commands successfully registered")
        except Exception as e:
            logger.warning("Could not set MAX bot commands: %s", e)

        while not self._stop_event.is_set():
            try:
                updates = await self.max_client.get_updates(offset=offset, limit=100, timeout=25)
                for update in updates:
                    # Update offset marker
                    up_id = update.get("update_id") or update.get("marker") or update.get("timestamp")
                    if isinstance(up_id, int):
                        offset = up_id + 1

                    await self._process_update(update)

            except asyncio.CancelledError:
                break
            except MAXApiError as e:
                logger.error("MAX API error in polling loop: %s", e)
                await asyncio.sleep(3)
            except Exception as e:
                logger.error("Unexpected error in MAX polling loop: %s", e, exc_info=True)
                await asyncio.sleep(2)

        logger.info("MAX Messenger polling loop stopped.")

    async def _process_update(self, update: Dict[str, Any]) -> None:
        """Route incoming MAX update."""
        update_type = update.get("update_type") or update.get("type")
        msg = update.get("message")

        if update_type in ("message_created", "bot_started") and msg:
            await self._handle_message(msg)

    async def _handle_message(self, message: Dict[str, Any]) -> None:
        """Handle incoming chat message in MAX."""
        sender = message.get("sender") or {}
        max_user_id = sender.get("user_id")
        if not max_user_id or sender.get("is_bot"):
            return

        body = message.get("body") or {}
        text = (body.get("text") or "").strip()

        # Handle commands
        if text.startswith("/start") or text == "/start":
            await self._cmd_start(max_user_id, text)
            return

        if text.startswith("/pair"):
            await self._cmd_pair(max_user_id, text)
            return

        if text.startswith("/unpair"):
            await self._cmd_unpair(max_user_id)
            return

        if text.startswith("/status") or text.startswith("/stats"):
            await self._cmd_stats(max_user_id)
            return

        # Check if text is a bare 6-char pairing code
        clean_code = text.upper()
        if len(clean_code) == 6 and not body.get("attachments"):
            code_info = await self.db.get_code_info(clean_code)
            if code_info and code_info["platform"] == "tg":
                await self._execute_pairing(max_user_id, clean_code)
                return

        # Standard forward to Telegram
        await self.bridge.handle_max_message(message)

    async def _cmd_start(self, max_user_id: int, text: str) -> None:
        """Handle /start in MAX."""
        parts = text.split(maxsplit=1)
        if len(parts) > 1:
            code = parts[1].strip().upper()
            await self._execute_pairing(max_user_id, code)
            return

        pairing = await self.db.get_pairing_by_max(max_user_id)
        if pairing:
            status = pairing.get("status", "active")
            status_desc = "✅ Активно" if status == "active" else f"⏳ Статус: {status}"
            await self.max_client.send_message(
                user_id=max_user_id,
                text=f"ℹ️ Вы уже сопряжены с аккаунтом Telegram (ID: {pairing['tg_user_id']})\n"
                f"Состояние: {status_desc}\n\n"
                "Любые пересланные сюда сообщения и файлы отправляются в Telegram.\n"
                "Для разрыва связи используйте команду /unpair.",
            )
            return

        code = await self.db.generate_pairing_code(
            "max", max_user_id, ttl_minutes=self.settings.pairing_code_ttl_minutes
        )
        await self.max_client.send_message(
            user_id=max_user_id,
            text=f"👋 Добро пожаловать в мост MAX ⇄ Telegram!\n\n"
            f"Ваш код сопряжения:\n{code}\n\n"
            f"Как связать аккаунты:\n"
            f"1. Откройте бота в Telegram.\n"
            f"2. Отправьте команду: /pair {code}\n"
            f"Либо наоборот: скопируйте код из Telegram и отправьте сюда: /pair КОД.\n\n"
            f"⏳ Код действителен {self.settings.pairing_code_ttl_minutes} минут.\n"
            f"📁 Лимит на размер файлов: до {self.settings.max_file_size_mb} МБ.",
        )

    async def _cmd_pair(self, max_user_id: int, text: str) -> None:
        """Handle /pair <CODE> in MAX."""
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            await self.max_client.send_message(
                user_id=max_user_id,
                text="Использование: /pair КОД\nПример: /pair A7X9B2",
            )
            return

        code = parts[1].strip().upper()
        await self._execute_pairing(max_user_id, code)

    async def _cmd_unpair(self, max_user_id: int) -> None:
        """Handle /unpair in MAX."""
        pairing = await self.db.get_pairing_by_max(max_user_id)
        if not pairing:
            await self.max_client.send_message(
                user_id=max_user_id,
                text="Вы не были сопряжены ни с одним аккаунтом Telegram.",
            )
            return

        tg_user_id = pairing["tg_user_id"]
        await self.db.unpair_max(max_user_id)
        await self.max_client.send_message(
            user_id=max_user_id,
            text="✅ Связь с аккаунтом Telegram успешно разорвана.",
        )

        # Notify TG user
        try:
            await self.bridge.tg_bot.send_message(
                chat_id=tg_user_id,
                text="ℹ️ Пользователь MAX разорвал сопряжение с вашим аккаунтом.",
            )
        except Exception as e:
            logger.warning("Could not notify TG user on unpair: %s", e)

        await self.bridge.notify_admin(
            f"🔌 <b>Разрыв связки:</b>\nMAX ID: <code>{max_user_id}</code>\nTG ID: <code>{tg_user_id}</code>"
        )

    async def _cmd_stats(self, max_user_id: int) -> None:
        """Handle /stats in MAX."""
        pairing = await self.db.get_pairing_by_max(max_user_id)
        stat = await self.db.get_user_stats(max_user_id=max_user_id)

        paired_info = "❌ Не сопряжен"
        if pairing:
            paired_info = f"✅ TG ID: {pairing['tg_user_id']} ({pairing.get('status', 'active')})"

        text = f"📊 Статистика моста:\n\nСопряжение: {paired_info}\n"
        if stat:
            mb = round(stat.get("bytes_transferred", 0) / (1024 * 1024), 2)
            text += (
                f"✉️ Сообщений MAX ➔ TG: {stat.get('max_to_tg_msgs', 0)}\n"
                f"✉️ Сообщений TG ➔ MAX: {stat.get('tg_to_max_msgs', 0)}\n"
                f"📎 Файлов MAX ➔ TG: {stat.get('max_to_tg_files', 0)}\n"
                f"📎 Файлов TG ➔ MAX: {stat.get('tg_to_max_files', 0)}\n"
                f"💾 Передано трафика: {mb} МБ\n"
            )
        else:
            text += "Пересылок пока не зафиксировано.\n"

        await self.max_client.send_message(user_id=max_user_id, text=text)

    async def _execute_pairing(self, max_user_id: int, code: str) -> None:
        """Execute pairing when code is entered in MAX."""
        code_info = await self.db.get_code_info(code)
        if not code_info:
            await self.max_client.send_message(
                user_id=max_user_id,
                text="❌ Неверный или истекший код сопряжения.\n"
                f"Убедитесь, что код получен в Telegram и прошло менее {self.settings.pairing_code_ttl_minutes} минут.",
            )
            return

        if code_info["platform"] != "tg":
            await self.max_client.send_message(
                user_id=max_user_id,
                text="⚠️ Этот код был сгенерирован в MAX. Введите его в боте Telegram.",
            )
            return

        tg_user_id = code_info["user_id"]
        await self.db.delete_code(code)

        initial_status = "pending_approval" if self.settings.require_admin_approval else "active"
        await self.db.create_pairing(tg_user_id, max_user_id, status=initial_status)

        if self.settings.require_admin_approval:
            await self.max_client.send_message(
                user_id=max_user_id,
                text="⏳ Запрос на сопряжение отправлен администратору на подтверждение.\n"
                "После одобрения сообщения начнут пересылаться.",
            )
            try:
                from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

                markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(text="✅ Одобрить", callback_data=f"approve_{tg_user_id}"),
                            InlineKeyboardButton(text="⛔ Заблокировать", callback_data=f"ban_{tg_user_id}"),
                        ]
                    ]
                )
                await self.bridge.notify_admin(
                    f"🔔 <b>Новый запрос на сопряжение (из MAX):</b>\n\n"
                    f"MAX ID: <code>{max_user_id}</code>\n"
                    f"TG ID: <code>{tg_user_id}</code>\n\n"
                    "Требуется подтверждение администратора.",
                    reply_markup=markup,
                )
            except Exception as e:
                logger.warning("Failed to notify admin: %s", e)
        else:
            await self.max_client.send_message(
                user_id=max_user_id,
                text="🎉 Сопряжение с Telegram успешно установлено!\nТеперь вы можете пересылать сообщения и файлы.",
            )
            try:
                await self.bridge.tg_bot.send_message(
                    chat_id=tg_user_id,
                    text="🎉 <b>Сопряжение с MAX успешно установлено!</b>\n"
                    f"Связано с MAX ID: <code>{max_user_id}</code>.",
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.warning("Could not notify TG user: %s", e)

            await self.bridge.notify_admin(
                f"🔗 <b>Новая связка (через MAX):</b>\nTG: <code>{tg_user_id}</code> ⇄ MAX: <code>{max_user_id}</code>"
            )
