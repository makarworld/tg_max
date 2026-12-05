import asyncio
import logging
import signal
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from src.bridge import BridgeManager
from src.config import get_settings
from src.database import Database
from src.max_bot import MAXBotRunner
from src.max_client import MAXClient
from src.tg_bot import setup_tg_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("main")


async def main() -> None:
    """Main application lifecycle entrypoint."""
    settings = get_settings()
    logging.getLogger().setLevel(settings.log_level.upper())

    if not settings.tg_bot_token:
        logger.error("TG_BOT_TOKEN is not set. Please configure .env file.")
        sys.exit(1)

    if not settings.max_bot_token:
        logger.error("MAX_BOT_TOKEN is not set. Please configure .env file.")
        sys.exit(1)

    logger.info("Initializing SQLite storage...")
    db = Database(settings.db_path)
    await db.init_db()

    # Telegram bot and dispatcher
    bot = Bot(
        token=settings.tg_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    # MAX Client
    max_client = MAXClient(
        token=settings.max_bot_token,
        base_url=settings.max_api_base_url,
    )

    # Bridge Manager
    bridge = BridgeManager(
        db=db,
        tg_bot=bot,
        max_client=max_client,
        settings=settings,
    )

    # Setup Telegram router
    tg_router = setup_tg_router(db=db, bridge=bridge, settings=settings)
    dp.include_router(tg_router)

    # Setup MAX Bot runner
    max_runner = MAXBotRunner(
        db=db,
        max_client=max_client,
        bridge=bridge,
        settings=settings,
    )

    # Lifecycle tasks
    tg_task: asyncio.Task | None = None
    max_task: asyncio.Task | None = None
    stop_event = asyncio.Event()

    def signal_handler() -> None:
        logger.info("Received termination signal, stopping...")
        max_runner.stop()
        stop_event.set()

    # Register signals (SIGINT, SIGTERM)
    loop = asyncio.get_running_loop()
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, signal_handler)

    # Send startup alert to bot owner
    await bridge.notify_admin(
        "🚀 <b>Бот-мост Telegram ⇄ MAX.ru успешно запущен!</b>\n"
        f"Режим проверки админом: <code>{settings.require_admin_approval}</code>\n"
        f"Лимит файлов: <code>{settings.max_file_size_mb} МБ</code>\n"
        f"База данных: <code>{settings.db_path}</code>"
    )

    try:
        tg_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
        max_task = asyncio.create_task(max_runner.start_polling())

        # Wait until stop_event is triggered or any task fails
        done, pending = await asyncio.wait(
            [tg_task, max_task, asyncio.create_task(stop_event.wait())],
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in pending:
            task.cancel()

    except (KeyboardInterrupt, SystemExit):
        logger.info("KeyboardInterrupt triggered.")
    finally:
        logger.info("Shutting down bot services...")
        max_runner.stop()

        await bridge.notify_admin("🛑 <b>Бот-мост Telegram ⇄ MAX остановлен.</b>")

        if tg_task and not tg_task.done():
            tg_task.cancel()
        if max_task and not max_task.done():
            max_task.cancel()

        await max_client.close()
        await bot.session.close()
        logger.info("All connections closed. Bye.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
