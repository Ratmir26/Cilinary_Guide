"""
Модуль для работы с TheMealDB API и база данных
"""
import aiohttp
import logging
import sqlite3
import json
import re
from typing import List, Dict, Optional
from urllib.parse import quote

logger = logging.getLogger(__name__)

# ======================= API НАСТРОЙКИ =======================
API_KEY = "1"
BASE = f"https://www.themealdb.com/api/json/v1/{API_KEY}/"
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)

# ======================= КЭШИ =======================
CATEGORIES_CACHE = None
INGREDIENTS_CACHE = None
AREAS_CACHE = None

# ======================= КОНСТАНТЫ =======================
MEALS_PER_PAGE = 10
FAVORITES_PER_PAGE = 8
HISTORY_PER_PAGE = 10

# Эмодзи для категорий
CATEGORY_EMOJIS = {
    "Beef": "🥩", "Chicken": "🍗", "Dessert": "🍰", "Vegetarian": "🥗",
    "Pasta": "🍝", "Seafood": "🦐", "Breakfast": "🥞", "Goat": "🐐",
    "Lamb": "🐑", "Miscellaneous": "🍽️", "Pork": "🥓", "Side": "🥙",
    "Starter": "🍤", "Vegan": "🌱", "Soup": "🍲", "Vegetable": "🥦",
    "Poultry": "🍗", "Pork": "🐷", "Lamb": "🐑", "Beef": "🐄"
}

# Кулинарные советы
CULINARY_TIPS = [
    "🧂 Совет: Добавление щепотки соли в кофе усиливает его сладость и уменьшает горечь!",
    "🥔 Совет: Чтобы картофель фри был хрустящим, замочите его в холодной воде на 30 минут перед жаркой.",
    "🍝 Совет: Всегда сохраняйте немного воды от варки пасты — она поможет сделать соус более кремовым.",
    "🥩 Совет: Дайте мясу отдохнуть после приготовления — так соки равномерно распределятся.",
    "🧄 Совет: Чтобы легко очистить чеснок, нажмите на него плоской стороной ножа.",
    "🍋 Совет: Капля лимонного сока предотвратит потемнение авокадо и яблок.",
    "🍚 Совет: Промывайте рис до прозрачной воды — так он будет менее клейким.",
    "🧅 Совет: Чтобы не плакать при нарезке лука, охладите его в морозилке на 15 минут.",
    "🍳 Совет: Добавляйте яйца в тесто комнатной температуры — так выпечка будет пышнее.",
    "🍅 Совет: Храните помидоры при комнатной температуре для лучшего вкуса.",
    "🌿 Совет: Свежие травы добавляйте в конце приготовления для сохранения аромата.",
    "🥛 Совет: Подогретое молоко лучше взбивается в пену для капучино.",
    "🍰 Совет: Чтобы торт был влажным, сбрызните коржи сахарным сиропом.",
    "🦐 Совет: Не переваривайте морепродукты — они станут резиновыми.",
    "🥑 Совет: Авокадо созреет быстрее, если положить его в бумажный пакет с бананом."
]

# Достижения
ACHIEVEMENTS = {
    "newbie": {"name": "👶 Новичок", "desc": "Просмотреть 5 рецептов", "emoji": "👶"},
    "foodie": {"name": "🍕 Гурман", "desc": "Добавить 10 рецептов в избранное", "emoji": "🍕"},
    "chef": {"name": "👨‍🍳 Шеф-повар", "desc": "Просмотреть 50 рецептов", "emoji": "👨‍🍳"},
    "explorer": {"name": "🧭 Исследователь", "desc": "Искать рецепты 10 раз", "emoji": "🧭"},
    "timer_master": {"name": "⏱️ Мастер таймера", "desc": "Использовать таймер 5 раз", "emoji": "⏱️"},
    "shopper": {"name": "🛒 Покупатель", "desc": "Добавить 10 товаров в списки покупок", "emoji": "🛒"},
    "rater": {"name": "⭐ Критик", "desc": "Оценить 10 рецептов", "emoji": "⭐"},
    "holiday_expert": {"name": "🎁 Праздничный эксперт", "desc": "Посмотреть все праздничные подборки", "emoji": "🎁"},
    "video_watcher": {"name": "🎬 Любитель видео", "desc": "Открыть 5 YouTube видео", "emoji": "🎬"}
}

# Праздники (категории должны существовать в TheMealDB)
HOLIDAYS = {
    "new_year": {"name": "🎄 Новый год", "categories": ["Starter", "Beef", "Dessert"]},
    "easter": {"name": "🐣 Пасха", "categories": ["Breakfast", "Dessert", "Vegetarian"]},
    "valentine": {"name": "❤️ День св. Валентина", "categories": ["Dessert", "Pasta", "Seafood"]},
    "halloween": {"name": "🎃 Хэллоуин", "categories": ["Dessert", "Miscellaneous", "Chicken"]},
    "thanksgiving": {"name": "🦃 День благодарения", "categories": ["Chicken", "Side", "Dessert"]},
    "christmas": {"name": "🎅 Рождество", "categories": ["Beef", "Side", "Dessert"]}
}

# ======================= ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =======================

def extract_youtube_id(url: str) -> Optional[str]:
    """Извлекает ID видео из YouTube URL"""
    if not url:
        return None

    # Паттерны для YouTube ссылок
    patterns = [
        r'(?:youtube\.com\/watch\?v=|youtu\.be\/|youtube\.com\/embed\/)([a-zA-Z0-9_-]{11})',
        r'youtube\.com\/watch\?.*v=([a-zA-Z0-9_-]{11})'
    ]

    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)

    return None

def format_youtube_url(url: str) -> str:
    """Форматирует YouTube URL для отображения"""
    if not url:
        return ""

    video_id = extract_youtube_id(url)
    if video_id:
        return f"https://youtu.be/{video_id}"

    return url

# ======================= ФУНКЦИИ API =======================

async def fetch_all_categories():
    global CATEGORIES_CACHE

    if CATEGORIES_CACHE:
        return CATEGORIES_CACHE

    url = BASE + "list.php?c=list"
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.json()
                CATEGORIES_CACHE = data.get("meals")
                return CATEGORIES_CACHE
    except Exception as e:
        logger.error(f"Failed to fetch all categories. Error: {e}")
        return None


async def fetch_meals_by_category(category: str):
    url = BASE + f"filter.php?c={quote(category)}"
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.json()
                return data.get("meals")
    except Exception as e:
        logger.error(f"Failed to fetch meals for category: {category}. Error: {e}")
        return None


async def fetch_meal_details(meal_id: str):
    url = BASE + f"lookup.php?i={quote(str(meal_id))}"
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.json()
                meals = data.get("meals")
                return meals[0] if meals else None
    except Exception as e:
        logger.error(f"Failed to fetch meal details for ID: {meal_id}. Error: {e}")
        return None


async def search_meal_by_name(name: str):
    """Поиск блюда по полному или частичному названию."""
    url = BASE + f"search.php?s={quote(name)}"
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.json()
                # Пустой список = «ничего не найдено», None = ошибка запроса.
                return data.get("meals") or []
    except Exception as e:
        logger.error(f"Failed to search meal by name: {name}. Error: {e}")
        return None


async def search_meals_by_letter(letter: str):
    """Поиск всех блюд, начинающихся на определенную букву."""
    if not letter:
        return None

    url = BASE + f"search.php?f={quote(letter[0])}"
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.json()
                # Пустой список = «ничего не найдено», None = ошибка запроса.
                return data.get("meals") or []
    except Exception as e:
        logger.error(f"Failed to search meals by letter: {letter}. Error: {e}")
        return None


async def fetch_random_meal():
    """Получение случайного блюда."""
    url = BASE + "random.php"
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.json()
                meals = data.get("meals")
                return meals[0] if meals else None
    except Exception as e:
        logger.error(f"Failed to fetch random meal. Error: {e}")
        return None

# ======================= КЛАСС БАЗЫ ДАННЫХ =======================

class Database:
    def __init__(self, db_path: str = "culinary_bot.db"):
        self.db_path = db_path
        self.init_db()

    def get_connection(self):
        """Создает соединение с базой данных"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self):
        """Инициализация базы данных"""
        conn = self.get_connection()
        cursor = conn.cursor()

        # Пользователи
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                language TEXT DEFAULT 'ru',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                achievements TEXT DEFAULT '[]',
                tips_received INTEGER DEFAULT 0,
                meals_viewed INTEGER DEFAULT 0,
                searches_made INTEGER DEFAULT 0,
                videos_opened INTEGER DEFAULT 0
            )
        ''')

        # Избранное
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS favorites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                meal_id TEXT,
                meal_name TEXT,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id),
                UNIQUE(user_id, meal_id)
            )
        ''')

        # История просмотров
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                meal_id TEXT,
                meal_name TEXT,
                viewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        ''')

        # Оценки рецептов
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ratings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                meal_id TEXT,
                rating INTEGER CHECK (rating >= 1 AND rating <= 5),
                comment TEXT,
                rated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id),
                UNIQUE(user_id, meal_id)
            )
        ''')

        # Списки покупок
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS shopping_lists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                list_name TEXT DEFAULT 'Основной',
                items TEXT DEFAULT '[]',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        ''')

        # Таймеры
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS timers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                minutes INTEGER,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        ''')

        # Просмотренные видео
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS watched_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                meal_id TEXT,
                video_url TEXT,
                watched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        ''')

        # Просмотры праздничных подборок
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS holiday_views (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                holiday_key TEXT,
                viewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, holiday_key),
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        ''')

        # Активные сообщения-экраны по чатам (для чистки истории чата)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ui_messages (
                chat_id INTEGER PRIMARY KEY,
                payload TEXT DEFAULT '{}',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Персистентный кэш переводов: ключ языка + исходный текст
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS translation_cache (
                cache_key TEXT PRIMARY KEY,
                translated_text TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Коммит создания таблиц
        conn.commit()

        # Миграция: убедимся, что в таблице users присутствуют все ожидаемые колонки
        try:
            cursor.execute("PRAGMA table_info(users)")
            existing_cols = [row[1] for row in cursor.fetchall()]
        except Exception:
            existing_cols = []

        expected_columns = {
            'username': "TEXT",
            'first_name': "TEXT",
            'language': "TEXT DEFAULT 'ru'",
            'created_at': "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            'achievements': "TEXT DEFAULT '[]'",
            'tips_received': "INTEGER DEFAULT 0",
            'meals_viewed': "INTEGER DEFAULT 0",
            'searches_made': "INTEGER DEFAULT 0",
            'videos_opened': "INTEGER DEFAULT 0"
        }

        for col, spec in expected_columns.items():
            if col not in existing_cols:
                try:
                    cursor.execute(f"ALTER TABLE users ADD COLUMN {col} {spec}")
                    logger.info(f"Добавлена колонка users.{col}")
                except sqlite3.OperationalError as e:
                    logger.warning(f"Не удалось добавить колонку users.{col}: {e}")

        # Миграция timers: флаг отправленного уведомления (для восстановления после рестарта)
        cursor.execute("PRAGMA table_info(timers)")
        timer_cols = [row[1] for row in cursor.fetchall()]
        if 'notified' not in timer_cols:
            try:
                cursor.execute("ALTER TABLE timers ADD COLUMN notified INTEGER DEFAULT 0")
                logger.info("Добавлена колонка timers.notified")
            except sqlite3.OperationalError as e:
                logger.warning(f"Не удалось добавить колонку timers.notified: {e}")
        if 'chat_id' not in timer_cols:
            try:
                cursor.execute("ALTER TABLE timers ADD COLUMN chat_id INTEGER")
                logger.info("Добавлена колонка timers.chat_id")
            except sqlite3.OperationalError as e:
                logger.warning(f"Не удалось добавить колонку timers.chat_id: {e}")

        conn.commit()
        conn.close()
        logger.info("База данных инициализирована (миграции выполнены)")

    # === Пользователи ===
    def add_user(self, user_id: int, username: str, first_name: str):
        """Добавление нового пользователя"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO users (user_id, username, first_name) VALUES (?, ?, ?)",
            (user_id, username, first_name)
        )
        conn.commit()
        conn.close()

    def update_user_stats(self, user_id: int, field: str, increment: int = 1):
        """Обновление статистики пользователя"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(f"UPDATE users SET {field} = {field} + ? WHERE user_id = ?", (increment, user_id))
        conn.commit()
        conn.close()

    def get_user_achievements(self, user_id: int) -> List[str]:
        """Получение достижений пользователя"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT achievements FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            return json.loads(row[0])
        return []

    def add_achievement(self, user_id: int, achievement_id: str):
        """Добавление достижения пользователю"""
        achievements = self.get_user_achievements(user_id)
        if achievement_id not in achievements:
            achievements.append(achievement_id)
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute("UPDATE users SET achievements = ? WHERE user_id = ?",
                         (json.dumps(achievements), user_id))
            conn.commit()
            conn.close()

    # === Избранное ===
    def add_to_favorites(self, user_id: int, meal_id: str, meal_name: str):
        """Добавление рецепта в избранное"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO favorites (user_id, meal_id, meal_name) VALUES (?, ?, ?)",
            (user_id, meal_id, meal_name)
        )
        conn.commit()
        conn.close()

    def remove_from_favorites(self, user_id: int, meal_id: str):
        """Удаление рецепта из избранного"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM favorites WHERE user_id = ? AND meal_id = ?",
            (user_id, meal_id)
        )
        conn.commit()
        conn.close()

    def is_favorite(self, user_id: int, meal_id: str) -> bool:
        """Проверка, находится ли рецепт в избранном"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM favorites WHERE user_id = ? AND meal_id = ? LIMIT 1",
            (user_id, meal_id)
        )
        result = cursor.fetchone() is not None
        conn.close()
        return result

    def get_favorites(self, user_id: int) -> List[Dict]:
        """Получение избранного пользователя"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT meal_id, meal_name, added_at FROM favorites WHERE user_id = ? ORDER BY added_at DESC",
            (user_id,)
        )
        results = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return results

    def get_favorites_count(self, user_id: int) -> int:
        """Получение количества избранных рецептов"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM favorites WHERE user_id = ?", (user_id,))
        count = cursor.fetchone()[0]
        conn.close()
        return count

    # === История ===
    def add_to_history(self, user_id: int, meal_id: str, meal_name: str):
        """Добавление рецепта в историю"""
        conn = self.get_connection()
        cursor = conn.cursor()

        cursor.execute(
            "INSERT INTO history (user_id, meal_id, meal_name) VALUES (?, ?, ?)",
            (user_id, meal_id, meal_name)
        )

        # Обновляем статистику
        cursor.execute("UPDATE users SET meals_viewed = meals_viewed + 1 WHERE user_id = ?", (user_id,))

        conn.commit()
        conn.close()

    def get_history(self, user_id: int, limit: int = 20) -> List[Dict]:
        """Получение истории пользователя"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT meal_id, meal_name, viewed_at FROM history WHERE user_id = ? ORDER BY viewed_at DESC LIMIT ?",
            (user_id, limit)
        )
        results = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return results

    # === Видео ===
    def add_video_watch(self, user_id: int, meal_id: str, video_url: str):
        """Добавление записи о просмотре видео"""
        conn = self.get_connection()
        cursor = conn.cursor()

        cursor.execute(
            "INSERT INTO watched_videos (user_id, meal_id, video_url) VALUES (?, ?, ?)",
            (user_id, meal_id, video_url)
        )

        # Обновляем статистику видео
        cursor.execute("UPDATE users SET videos_opened = videos_opened + 1 WHERE user_id = ?", (user_id,))

        conn.commit()
        conn.close()

    def get_videos_watched_count(self, user_id: int) -> int:
        """Получение количества просмотренных видео"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT videos_opened FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row and row[0] else 0

    # === Рейтинги ===
    def add_rating(self, user_id: int, meal_id: str, rating: int, comment: str = ""):
        """Добавление оценки рецепта"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO ratings (user_id, meal_id, rating, comment) VALUES (?, ?, ?, ?)",
            (user_id, meal_id, rating, comment)
        )
        conn.commit()
        conn.close()

    def get_ratings_count(self, user_id: int) -> int:
        """Количество оценённых рецептов"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM ratings WHERE user_id = ?", (user_id,))
        count = cursor.fetchone()[0]
        conn.close()
        return count or 0

    # === Праздники ===
    def add_holiday_view(self, user_id: int, holiday_key: str):
        """Отметка просмотра праздничной подборки"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO holiday_views (user_id, holiday_key) VALUES (?, ?)",
            (user_id, holiday_key)
        )
        conn.commit()
        conn.close()

    def get_holiday_views_count(self, user_id: int) -> int:
        """Количество уникальных просмотренных праздничных подборок"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM holiday_views WHERE user_id = ?", (user_id,))
        count = cursor.fetchone()[0]
        conn.close()
        return count or 0

    # === Персистентный кэш переводов ===
    def get_translations(self, keys: List[str]) -> Dict[str, str]:
        """Возвращает сохранённые переводы для набора ключей одним запросом."""
        unique = [key for key in dict.fromkeys(keys) if key]
        if not unique:
            return {}

        conn = self.get_connection()
        result: Dict[str, str] = {}
        try:
            cursor = conn.cursor()
            # SQLite ограничивает число параметров в одном запросе — режем на части
            for start in range(0, len(unique), 500):
                chunk = unique[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                cursor.execute(
                    f"SELECT cache_key, translated_text FROM translation_cache "
                    f"WHERE cache_key IN ({placeholders})",
                    chunk,
                )
                for cache_key, translated_text in cursor.fetchall():
                    if translated_text:
                        result[cache_key] = translated_text
        except sqlite3.Error as e:
            logger.warning("Не удалось прочитать кэш переводов: %s", e)
            return {}
        finally:
            conn.close()
        return result

    def save_translations(self, entries: Dict[str, str]) -> None:
        """Сохраняет пачку переводов (upsert по ключу)."""
        rows = [
            (str(key), str(value))
            for key, value in (entries or {}).items()
            if key and value
        ]
        if not rows:
            return

        conn = self.get_connection()
        try:
            conn.executemany(
                "INSERT INTO translation_cache "
                "(cache_key, translated_text, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(cache_key) DO UPDATE SET "
                "translated_text = excluded.translated_text, "
                "updated_at = CURRENT_TIMESTAMP",
                rows,
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.warning("Не удалось сохранить кэш переводов: %s", e)
        finally:
            conn.close()

    # === Сообщения-экраны (UI) ===
    def get_ui_messages(self, chat_id: int) -> Dict:
        """Возвращает сохранённое состояние экранов чата.

        Формат: {"screen": [{"id": ..., "kind": "text"}], "transient": [...]}.
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT payload FROM ui_messages WHERE chat_id = ?", (chat_id,))
        row = cursor.fetchone()
        conn.close()

        if not row or not row[0]:
            return {"screen": [], "transient": []}

        try:
            payload = json.loads(row[0])
        except (TypeError, ValueError):
            return {"screen": [], "transient": []}

        if not isinstance(payload, dict):
            return {"screen": [], "transient": []}

        return {
            "screen": payload.get("screen") or [],
            "transient": payload.get("transient") or [],
        }

    def set_ui_messages(self, chat_id: int, payload: Dict):
        """Сохраняет состояние экранов чата."""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO ui_messages (chat_id, payload, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(chat_id) DO UPDATE SET "
            "payload = excluded.payload, updated_at = CURRENT_TIMESTAMP",
            (chat_id, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
        conn.close()

    def clear_ui_messages(self, chat_id: int):
        """Удаляет сохранённое состояние экранов чата."""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ui_messages WHERE chat_id = ?", (chat_id,))
        conn.commit()
        conn.close()

    def get_all_ui_messages(self) -> List[Dict]:
        """Все сохранённые состояния экранов (для очистки после рестарта)."""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT chat_id, payload FROM ui_messages")
        results = []
        for row in cursor.fetchall():
            try:
                payload = json.loads(row[1]) if row[1] else {}
            except (TypeError, ValueError):
                payload = {}
            results.append({"chat_id": row[0], "payload": payload})
        conn.close()
        return results

    # === Списки покупок ===
    def add_to_shopping_list(self, user_id: int, items: List[str], list_name: str = "Основной"):
        """Добавление товаров в список покупок"""
        conn = self.get_connection()
        cursor = conn.cursor()

        # Получаем текущий список
        cursor.execute(
            "SELECT items FROM shopping_lists WHERE user_id = ? AND list_name = ?",
            (user_id, list_name)
        )
        row = cursor.fetchone()

        if row:
            current_items = json.loads(row[0])
            merged = list(current_items)
            for item in items:
                if item not in merged:
                    merged.append(item)
            cursor.execute(
                "UPDATE shopping_lists SET items = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND list_name = ?",
                (json.dumps(merged), user_id, list_name)
            )
        else:
            unique_items = []
            for item in items:
                if item not in unique_items:
                    unique_items.append(item)
            cursor.execute(
                "INSERT INTO shopping_lists (user_id, list_name, items) VALUES (?, ?, ?)",
                (user_id, list_name, json.dumps(unique_items))
            )

        conn.commit()
        conn.close()

    def get_shopping_lists(self, user_id: int) -> List[Dict]:
        """Получение списков покупок пользователя"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT list_name, items, updated_at FROM shopping_lists WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,)
        )
        results = []
        for row in cursor.fetchall():
            data = dict(row)
            data['items'] = json.loads(data['items'])
            results.append(data)
        conn.close()
        return results

    def clear_shopping_list(self, user_id: int, list_name: str = "Основной"):
        """Очистка списка покупок"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM shopping_lists WHERE user_id = ? AND list_name = ?",
            (user_id, list_name)
        )
        conn.commit()
        conn.close()

    # === Таймеры ===
    def add_timer(self, user_id: int, minutes: int, chat_id: int = None) -> int:
        """Добавление записи о запущенном таймере. Возвращает id таймера."""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO timers (user_id, minutes, chat_id) VALUES (?, ?, ?)",
            (user_id, minutes, chat_id or user_id)
        )
        timer_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return timer_id

    def get_pending_timers(self) -> List[Dict]:
        """Незавершённые таймеры с прошедшим временем в секундах."""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, user_id, chat_id, minutes, "
            "(strftime('%s','now') - strftime('%s', started_at)) AS elapsed "
            "FROM timers WHERE notified = 0 ORDER BY id"
        )
        results = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return results

    def mark_timer_notified(self, timer_id: int):
        """Отметка таймера как завершённого"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE timers SET notified = 1 WHERE id = ?", (timer_id,))
        conn.commit()
        conn.close()

    def get_timers_count(self, user_id: int) -> int:
        """Получение количества использований таймера"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM timers WHERE user_id = ?", (user_id,))
        count = cursor.fetchone()[0]
        conn.close()
        return count

    # === Статистика ===
    def get_user_stats(self, user_id: int) -> Dict:
        """Получение статистики пользователя"""
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT meals_viewed, searches_made, tips_received, videos_opened FROM users WHERE user_id = ?",
            (user_id,)
        )
        row = cursor.fetchone()
        conn.close()

        if row:
            return {
                'meals_viewed': row[0] or 0,
                'searches_made': row[1] or 0,
                'tips_received': row[2] or 0,
                'videos_opened': row[3] or 0,
                'favorites_count': self.get_favorites_count(user_id),
                'timers_count': self.get_timers_count(user_id),
                'ratings_count': self.get_ratings_count(user_id),
                'holiday_views_count': self.get_holiday_views_count(user_id)
            }
        return {}