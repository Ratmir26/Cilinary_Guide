import logging
import os
import re

from aiogram import Bot, Dispatcher, BaseMiddleware
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.state import State, StatesGroup
from dotenv import load_dotenv

from culinary_api import Database

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Токен берём из переменных окружения / файла .env (рядом с bot.py)
load_dotenv()

TOKEN = (os.getenv("BOT_TOKEN") or "").strip()

if not TOKEN:
    raise RuntimeError(
        "Не задан токен бота (BOT_TOKEN).\n"
        "1. Откройте @BotFather в Telegram и получите токен:\n"
        "   /mybots -> выберите бота -> API Token\n"
        "   (или создайте нового бота командой /newbot).\n"
        "2. В папке проекта создайте файл .env со строкой:\n"
        "   BOT_TOKEN=123456789:AA...\n"
        "3. Запустите бота снова: python bot.py"
    )

if not re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{30,}", TOKEN):
    raise RuntimeError(
        "BOT_TOKEN имеет неверный формат. Ожидается что-то вроде "
        "'123456789:AAExampleTokenFromBotFather'.\n"
        f"Сейчас в токене {len(TOKEN)} символов — проверьте, что скопировали его целиком."
    )

logger.info("Токен загружен (оканчивается на ...%s)", TOKEN[-4:])

# Инициализация бота и зависимостей
bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())
db = Database()


class CulinaryState(StatesGroup):
    waiting_for_query = State()
    waiting_for_letter = State()
    waiting_for_timer = State()
    waiting_for_shopping = State()


# Пользователи, которых уже сохранили в БД в этом процессе
_seen_users = set()


class UserMiddleware(BaseMiddleware):
    """Гарантирует, что пользователь есть в БД до обработки апдейта."""

    async def __call__(self, handler, event, data):
        user = getattr(event, 'from_user', None)
        if user is not None and user.id not in _seen_users:
            try:
                db.add_user(user.id, user.username or '', user.first_name or '')
                _seen_users.add(user.id)
            except Exception:
                logger.exception("Не удалось сохранить пользователя %s", user.id)
        return await handler(event, data)


class ClearStateMiddleware(BaseMiddleware):
    """Сбрасывает FSM-состояние при нажатии любой кнопки.

    Иначе после отмены ввода (например, поиска) следующее сообщение
    пользователя всё ещё воспринималось бы как поисковый запрос.
    """

    async def __call__(self, handler, event, data):
        state = data.get("state")
        if state is not None:
            try:
                await state.clear()
            except Exception:
                logger.exception("Не удалось сбросить состояние FSM")
        return await handler(event, data)


dp.message.outer_middleware(UserMiddleware())
dp.callback_query.outer_middleware(UserMiddleware())
dp.callback_query.outer_middleware(ClearStateMiddleware())
