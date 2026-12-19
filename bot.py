"""
Минимальный entrypoint приложения: импортирует `handlers` (регистрация обработчиков)
и запускает polling бота.
"""
import asyncio

from aiogram.exceptions import (
    TelegramUnauthorizedError,
    TelegramNetworkError,
    TelegramConflictError,
)

from core import bot, dp, logger

# При импорте `handlers` регистрируются все обработчики на диспетчер `dp`
import handlers  # noqa: F401
import ui


async def main():
    logger.info("Запуск кулинарного бота...")

    try:
        try:
            me = await bot.get_me()
        except TelegramUnauthorizedError:
            logger.error(
                "Telegram отклонил токен: Unauthorized.\n"
                "Токен в .env (BOT_TOKEN) недействителен или был отозван.\n"
                "Что делать:\n"
                "  1. Откройте @BotFather -> /mybots -> ваш бот -> API Token -> Revoke,\n"
                "     получите новый токен.\n"
                "  2. Вставьте его в файл .env: BOT_TOKEN=новый_токен\n"
                "  3. Перезапустите: python bot.py"
            )
            return
        except TelegramConflictError:
            logger.error(
                "Бот уже запущен в другом месте (Conflict: terminated by other getUpdates).\n"
                "Остановите второй экземпляр и запустите один."
            )
            return
        except TelegramNetworkError as e:
            logger.error(
                "Нет связи с Telegram API: %s\n"
                "Проверьте интернет/прокси и попробуйте снова.", e
            )
            return

        logger.info("Подключено к Telegram: @%s (id=%s)", me.username, me.id)

        # Ошибка на этом этапе не должна мешать боту запуститься.
        try:
            await ui.cleanup_after_restart()
        except Exception:
            logger.exception("Не удалось очистить старые служебные сообщения")

        try:
            await handlers.resume_pending_timers()
        except Exception:
            logger.exception("Не удалось восстановить таймеры")

        # aiogram 3.17: drop_pending_updates в start_polling/get_updates нет
        # (он есть только у deleteWebhook/setWebhook), поэтому поведение прежнее.
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем")
