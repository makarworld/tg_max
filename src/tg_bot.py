import asyncio
import logging
from typing import Any, Callable, Dict, List

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from src.bridge import BridgeManager
from src.config import Settings
from src.database import Database

logger = logging.getLogger(__name__)


class MediaGroupMiddleware(BaseMiddleware):
    """Collects individual messages from a Telegram album into a single list."""

    def __init__(self, latency: float = 0.5):
        super().__init__()
        self.latency = latency
        self.albums: Dict[str, List[Message]] = {}

    async def __call__(
        self,
        handler: Callable[[Message, Dict[str, Any]], Any],
        event: Message,
        data: Dict[str, Any],
    ) -> Any:
        if not event.media_group_id:
            return await handler(event, data)

        mg_id = event.media_group_id
        if mg_id not in self.albums:
            self.albums[mg_id] = [event]
            await asyncio.sleep(self.latency)
            data["album"] = self.albums.pop(mg_id, [event])
            return await handler(event, data)
        else:
            self.albums[mg_id].append(event)
            return None


def setup_tg_router(
    db: Database,
    bridge: BridgeManager,
    settings: Settings,
) -> Router:
    """Setup and configure Telegram router and handlers."""
    router = Router(name="tg_bridge_router")
    router.message.middleware(MediaGroupMiddleware())

    # ── /start command ───────────────────────────────────────────────────────

    @router.message(CommandStart())
    async def cmd_start(message: Message, command: CommandStart) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not user_id:
            return

        if settings.allowed_tg_users and user_id not in settings.allowed_tg_users and user_id != settings.owner_tg_id:
            await message.reply("⛔ Бот находится в закрытом режиме. Доступ ограничен.")
            return

        # Check deep-link args (e.g. /start CODE)
        code_arg = (command.args or "").strip().upper()
        if code_arg:
            await process_pairing_attempt(message, code_arg, user_id, db, bridge, settings)
            return

        # Check existing pairing
        pairing = await db.get_pairing_by_tg(user_id)
        if pairing:
            status = pairing.get("status", "active")
            status_desc = "✅ Активно" if status == "active" else f"⏳ Статус: {status}"
            await message.reply(
                f"ℹ️ <b>Вы уже сопряжены с аккаунтом MAX</b>\n\n"
                f"MAX ID: <code>{pairing['max_user_id']}</code>\n"
                f"Состояние: {status_desc}\n\n"
                "Все пересылаемые сюда сообщения и файлы автоматически отправляются в MAX.\n"
                "Для разрыва связи используйте команду /unpair.",
                parse_mode="HTML",
            )
            return

        # Generate fresh pairing code for Telegram user
        code = await db.generate_pairing_code("tg", user_id, ttl_minutes=settings.pairing_code_ttl_minutes)
        await message.reply(
            f"👋 <b>Добро пожаловать в мост Telegram ⇄ MAX.ru!</b>\n\n"
            f"Ваш код сопряжения:\n<code>{code}</code>\n\n"
            f"<b>Как связать аккаунты:</b>\n"
            f"1. Откройте бота в <b>MAX</b>.\n"
            f"2. Отправьте туда команду <code>/pair {code}</code> или просто перешлите этот код.\n"
            f"Либо наоборот: скопируйте код из бота в MAX и отправьте сюда: <code>/pair КОД</code>.\n\n"
            f"⏳ <i>Код действителен {settings.pairing_code_ttl_minutes} минут.</i>\n"
            f"📁 <i>Лимит на размер файлов: до {settings.max_file_size_mb} МБ. Тексты сообщений не сохраняются.</i>",
            parse_mode="HTML",
        )

    # ── /pair command ────────────────────────────────────────────────────────

    @router.message(Command("pair"))
    async def cmd_pair(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not user_id:
            return

        parts = (message.text or "").strip().split(maxsplit=1)
        if len(parts) < 2:
            await message.reply(
                "Использование: <code>/pair КОД</code>\nПример: <code>/pair A7X9B2</code>", parse_mode="HTML"
            )
            return

        code = parts[1].strip().upper()
        await process_pairing_attempt(message, code, user_id, db, bridge, settings)

    # ── /unpair command ──────────────────────────────────────────────────────

    @router.message(Command("unpair"))
    async def cmd_unpair(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        pairing = await db.get_pairing_by_tg(user_id)
        if not pairing:
            await message.reply("Вы не были сопряжены ни с одним аккаунтом MAX.")
            return

        max_user_id = pairing["max_user_id"]
        await db.unpair_tg(user_id)
        await message.reply("✅ Связь с аккаунтом MAX разорвана.")

        # Notify MAX user
        try:
            await bridge.max_client.send_message(
                user_id=max_user_id,
                text="ℹ️ Пользователь Telegram разорвал сопряжение с вашим аккаунтом.",
            )
        except Exception as e:
            logger.warning("Could not notify MAX user on unpair: %s", e)

        await bridge.notify_admin(
            f"🔌 <b>Разрыв связки:</b>\nTG ID: <code>{user_id}</code>\nMAX ID: <code>{max_user_id}</code>"
        )

    # ── /status & /stats commands ────────────────────────────────────────────

    @router.message(Command("status"))
    @router.message(Command("stats"))
    async def cmd_stats(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        pairing = await db.get_pairing_by_tg(user_id)
        user_stat = await db.get_user_stats(tg_user_id=user_id)

        paired_info = "❌ Не сопряжен"
        if pairing:
            paired_info = (
                f"✅ MAX ID: <code>{pairing['max_user_id']}</code> (статус: {pairing.get('status', 'active')})"
            )

        text = f"📊 <b>Статистика моста:</b>\n\nСопряжение: {paired_info}\n"

        if user_stat:
            mb = round(user_stat.get("bytes_transferred", 0) / (1024 * 1024), 2)
            text += (
                f"✉️ Сообщений TG ➔ MAX: <b>{user_stat.get('tg_to_max_msgs', 0)}</b>\n"
                f"✉️ Сообщений MAX ➔ TG: <b>{user_stat.get('max_to_tg_msgs', 0)}</b>\n"
                f"📎 Файлов TG ➔ MAX: <b>{user_stat.get('tg_to_max_files', 0)}</b>\n"
                f"📎 Файлов MAX ➔ TG: <b>{user_stat.get('max_to_tg_files', 0)}</b>\n"
                f"💾 Передано трафика: <b>{mb} МБ</b>\n"
            )
        else:
            text += "Пересылок ещё не зафиксировано.\n"

        # Global stats if owner
        if user_id == settings.owner_tg_id:
            glob = await db.get_global_stats()
            total_mb = round(glob["total_bytes"] / (1024 * 1024), 2)
            text += (
                f"\n👑 <b>Глобальные показатели бота (Админ):</b>\n"
                f"Активных связок: <b>{glob['active_pairings']}</b>\n"
                f"Всего сообщений: <b>{glob['tg_to_max_msgs'] + glob['max_to_tg_msgs']}</b>\n"
                f"Всего файлов: <b>{glob['tg_to_max_files'] + glob['max_to_tg_files']}</b>\n"
                f"Всего передано: <b>{total_mb} МБ</b>"
            )

        await message.reply(text, parse_mode="HTML")

    # ── Admin Callbacks ──────────────────────────────────────────────────────

    @router.callback_query(F.data.startswith("approve_"))
    async def cb_approve(callback: CallbackQuery) -> None:
        if callback.from_user.id != settings.owner_tg_id:
            await callback.answer("Только для владельца бота", show_alert=True)
            return

        tg_id = int(callback.data.replace("approve_", ""))
        pairing = await db.get_pairing_by_tg(tg_id)
        if not pairing:
            await callback.answer("Связка не найдена", show_alert=True)
            return

        await db.update_pairing_status(tg_id, "active")
        await callback.message.edit_text(
            f"✅ Сопряжение для TG <code>{tg_id}</code> и MAX <code>{pairing['max_user_id']}</code> одобрено!",
            parse_mode="HTML",
        )
        await callback.answer("Одобрено!")

        # Notify TG user
        try:
            await bridge.tg_bot.send_message(
                chat_id=tg_id,
                text="🎉 <b>Ваше сопряжение с MAX одобрено администратором!</b>\nТеперь вы можете пересылать сообщения.",
                parse_mode="HTML",
            )
        except Exception as e:
            logger.warning("Failed to notify approved TG user: %s", e)

        # Notify MAX user
        try:
            await bridge.max_client.send_message(
                user_id=pairing["max_user_id"],
                text="🎉 Ваше сопряжение с Telegram одобрено администратором! Теперь вы можете пересылать сообщения.",
            )
        except Exception as e:
            logger.warning("Failed to notify approved MAX user: %s", e)

    @router.callback_query(F.data.startswith("ban_"))
    async def cb_ban(callback: CallbackQuery) -> None:
        if callback.from_user.id != settings.owner_tg_id:
            await callback.answer("Только для владельца бота", show_alert=True)
            return

        tg_id = int(callback.data.replace("ban_", ""))
        await db.update_pairing_status(tg_id, "blocked")
        await callback.message.edit_text(
            f"⛔ Сопряжение для TG <code>{tg_id}</code> заблокировано администратором.",
            parse_mode="HTML",
        )
        await callback.answer("Заблокировано!")

    # ── Message Relay Handlers ───────────────────────────────────────────────

    @router.message()
    async def handle_incoming_tg(message: Message, album: List[Message] = None) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not user_id:
            return

        # Check if user sent a bare pairing code (e.g. 6 chars uppercase/digits)
        text = (message.text or "").strip().upper()
        if len(text) == 6 and not message.forward_origin and not album:
            code_info = await db.get_code_info(text)
            if code_info and code_info["platform"] == "max":
                await process_pairing_attempt(message, text, user_id, db, bridge, settings)
                return

        # Process media group or single message
        if album:
            await bridge.handle_tg_media_group(album)
        else:
            await bridge.handle_tg_message(message)

    return router


async def process_pairing_attempt(
    message: Message,
    code: str,
    tg_user_id: int,
    db: Database,
    bridge: BridgeManager,
    settings: Settings,
) -> None:
    """Validate and establish pairing with MAX account from Telegram."""
    code_info = await db.get_code_info(code)
    if not code_info:
        await message.reply(
            "❌ Неверный или истекший код сопряжения.\n"
            "Убедитесь, что код сгенерирован в боте MAX и прошло менее "
            f"{settings.pairing_code_ttl_minutes} минут."
        )
        return

    if code_info["platform"] != "max":
        await message.reply("⚠️ Этот код был сгенерирован в Telegram. Введите его в боте MAX, а не здесь.")
        return

    max_user_id = code_info["user_id"]
    await db.delete_code(code)

    initial_status = "pending_approval" if settings.require_admin_approval else "active"
    await db.create_pairing(tg_user_id, max_user_id, status=initial_status)

    user_info = (
        f"@{message.from_user.username}" if message.from_user and message.from_user.username else f"ID {tg_user_id}"
    )

    if settings.require_admin_approval:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Одобрить", callback_data=f"approve_{tg_user_id}"),
                    InlineKeyboardButton(text="⛔ Заблокировать", callback_data=f"ban_{tg_user_id}"),
                ]
            ]
        )
        await bridge.notify_admin(
            f"🔔 <b>Новый запрос на сопряжение:</b>\n\n"
            f"TG: {user_info} (<code>{tg_user_id}</code>)\n"
            f"MAX ID: <code>{max_user_id}</code>\n\n"
            "Требуется подтверждение администратора.",
            reply_markup=markup,
        )
        await message.reply(
            "⏳ Запрос на сопряжение отправлен на модерацию администратору бота.\n"
            "После одобрения вам придет уведомление."
        )
        try:
            await bridge.max_client.send_message(
                user_id=max_user_id,
                text="⏳ Запрос на сопряжение с Telegram отправлен на модерацию администратору.",
            )
        except Exception as e:
            logger.warning("Failed to notify MAX user: %s", e)
    else:
        await message.reply(
            "🎉 <b>Сопряжение успешно установлено!</b>\n\n"
            f"Связано с MAX ID: <code>{max_user_id}</code>.\n"
            "Теперь любые сообщения и файлы (до 20 МБ), пересланные сюда, попадут в ваш чат в MAX.",
            parse_mode="HTML",
        )
        try:
            await bridge.max_client.send_message(
                user_id=max_user_id,
                text="🎉 Сопряжение с Telegram успешно установлено!\nТеперь сообщения будут пересылаться между ботами.",
            )
        except Exception as e:
            logger.warning("Failed to notify MAX user: %s", e)

        await bridge.notify_admin(
            f"🔗 <b>Новая связка:</b>\nTG: {user_info} (<code>{tg_user_id}</code>) ⇄ MAX: <code>{max_user_id}</code>"
        )
