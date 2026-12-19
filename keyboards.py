"""
Модуль для создания всех клавиатур бота
"""
import math
from typing import List, Dict
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from culinary_api import CATEGORY_EMOJIS

# Константы для пагинации (дублируем для удобства)
MEALS_PER_PAGE = 10
FAVORITES_PER_PAGE = 8
HISTORY_PER_PAGE = 10

# ======================= ОСНОВНЫЕ КЛАВИАТУРЫ =======================

def get_main_menu_keyboard():
    """Главное меню бота"""
    keyboard = [
        [
            InlineKeyboardButton(text="🍽️ Категории", callback_data="main_categories"),
            InlineKeyboardButton(text="🔍 Поиск", callback_data="main_search")
        ],
        [
            InlineKeyboardButton(text="🎲 Случайное блюдо", callback_data="main_random"),
            InlineKeyboardButton(text="⭐ Избранное", callback_data="main_favorites")
        ],
        [
            InlineKeyboardButton(text="🛒 Список покупок", callback_data="main_shopping"),
            InlineKeyboardButton(text="⏰ Таймер", callback_data="main_timer")
        ],
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data="main_stats"),
            InlineKeyboardButton(text="🎁 Праздники", callback_data="main_holidays")
        ],
        [
            InlineKeyboardButton(text="🧠 Советы", callback_data="main_tips"),
            InlineKeyboardButton(text="🏆 Достижения", callback_data="main_achievements")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_category_keyboard(categories):
    """Клавиатура с категориями"""
    keyboard = []
    row = []

    for i, c in enumerate(categories):
        name = c["strCategory"]
        emoji = CATEGORY_EMOJIS.get(name, "🍽️")

        row.append(
            InlineKeyboardButton(text=f"{emoji} {name}", callback_data=f"cat_{name}")
        )
        if len(row) == 3:
            keyboard.append(row)
            row = []

    if row:
        keyboard.append(row)

    keyboard.append([
        InlineKeyboardButton(text="◀️ В главное меню", callback_data="main_menu")
    ])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_search_options_keyboard():
    """Опции поиска"""
    keyboard = [
        [InlineKeyboardButton(text="🔤 По названию", callback_data="search_name")],
        [InlineKeyboardButton(text="🔡 По первой букве", callback_data="search_letter")],
        [InlineKeyboardButton(text="◀️ В главное меню", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_meals_keyboard(meals, context_name: str, page: int = 0, is_search: bool = False,
                       page_type: str = None, back_callback: str = "back_to_categories",
                       back_text: str = "◀️ Назад"):
    """
    Клавиатура для списка блюд с пагинацией
    :param context_name: Название категории или поисковый запрос.
    :param is_search: True, если это результаты поиска.
    :param page_type: cat / search / letter / holiday.
    :param back_callback: callback кнопки «Назад».
    """
    keyboard = []
    total_meals = len(meals)
    total_pages = math.ceil(total_meals / MEALS_PER_PAGE)

    start_index = page * MEALS_PER_PAGE
    end_index = start_index + MEALS_PER_PAGE
    meals_to_show = meals[start_index:end_index]

    # Кнопки для блюд
    for m in meals_to_show:
        keyboard.append([
            InlineKeyboardButton(
                text=f"🍽️ {m['strMeal'][:30]}",
                callback_data=f"meal_{m['idMeal']}"
            )
        ])

    # Определение типа для callback_data пагинации
    page_type = page_type or ("search" if is_search else "cat")

    # Кнопки пагинации
    if total_pages > 1:
        nav_row = []

        # Кнопка "Предыдущая"
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️",
                    callback_data=f"pg|{page_type}|{context_name}|{page - 1}"
                )
            )

        nav_row.append(
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="ignore")
        )

        # Кнопка "Следующая"
        if page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="➡️",
                    callback_data=f"pg|{page_type}|{context_name}|{page + 1}"
                )
            )

        keyboard.append(nav_row)

    # Кнопка "Назад"
    keyboard.append([
        InlineKeyboardButton(text=back_text, callback_data=back_callback)
    ])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_meal_details_keyboard(meal_id: str, is_favorite: bool = False, has_youtube: bool = False):
    """Клавиатура для деталей рецепта"""
    keyboard = []

    # Основные действия
    fav_text = "💛 В избранном" if is_favorite else "⭐ В избранное"
    fav_callback = f"fav_remove_{meal_id}" if is_favorite else f"fav_add_{meal_id}"

    # Первый ряд: Избранное и Список покупок
    keyboard.append([
        InlineKeyboardButton(text=fav_text, callback_data=fav_callback),
        InlineKeyboardButton(text="🛒 Список покупок", callback_data=f"shopping_{meal_id}")
    ])

    # Второй ряд: Таймер и Оценить
    keyboard.append([
        InlineKeyboardButton(text="⏰ Таймер", callback_data=f"timer_meal_{meal_id}"),
        InlineKeyboardButton(text="📝 Оценить", callback_data=f"rate_{meal_id}")
    ])

    # Третий ряд: YouTube кнопка (если есть видео)
    if has_youtube:
        keyboard.append([
            InlineKeyboardButton(text="🎬 Смотреть на YouTube", callback_data=f"youtube_{meal_id}")
        ])

    # Четвертый ряд: Назад и В меню
    keyboard.append([
        InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_list"),
        InlineKeyboardButton(text="🏠 В меню", callback_data="main_menu")
    ])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_youtube_keyboard(youtube_url: str, meal_id: str):
    """Клавиатура с YouTube ссылкой"""
    keyboard = []

    if youtube_url:
        # Кнопка для открытия YouTube
        keyboard.append([
            InlineKeyboardButton(text="🎬 Открыть видео на YouTube", url=youtube_url)
        ])

        # Кнопка для отслеживания просмотра
        keyboard.append([
            InlineKeyboardButton(text="✅ Я посмотрел видео", callback_data=f"watched_video_{meal_id}")
        ])

    # Кнопка назад
    keyboard.append([
        InlineKeyboardButton(text="◀️ Назад к рецепту", callback_data=f"meal_{meal_id}")
    ])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


# ======================= СПЕЦИАЛЬНЫЕ КЛАВИАТУРЫ =======================

def get_favorites_keyboard(favorites: List[Dict], page: int = 0):
    """Клавиатура для избранного"""
    keyboard = []
    total_favorites = len(favorites)
    total_pages = math.ceil(total_favorites / FAVORITES_PER_PAGE)

    start_index = page * FAVORITES_PER_PAGE
    end_index = start_index + FAVORITES_PER_PAGE
    favorites_to_show = favorites[start_index:end_index]

    # Кнопки избранного
    for fav in favorites_to_show:
        keyboard.append([
            InlineKeyboardButton(
                text=f"⭐ {fav['meal_name'][:25]}",
                callback_data=f"meal_{fav['meal_id']}"
            )
        ])

    # Пагинация для избранного
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️",
                    callback_data=f"fav_page_{page - 1}"
                )
            )
        nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="ignore"))
        if page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="➡️",
                    callback_data=f"fav_page_{page + 1}"
                )
            )
        keyboard.append(nav_row)

    keyboard.append([
        InlineKeyboardButton(text="◀️ В главное меню", callback_data="main_menu")
    ])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_timer_keyboard():
    """Клавиатура таймера (оверлей)"""
    keyboard = [
        [InlineKeyboardButton(text="⏱️ 5 минут", callback_data="timer_min_5")],
        [InlineKeyboardButton(text="⏱️ 10 минут", callback_data="timer_min_10")],
        [InlineKeyboardButton(text="⏱️ 15 минут", callback_data="timer_min_15")],
        [InlineKeyboardButton(text="⏱️ 30 минут", callback_data="timer_min_30")],
        [InlineKeyboardButton(text="⏱️ 60 минут", callback_data="timer_min_60")],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data="timer_cancel")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_shopping_list_keyboard():
    """Клавиатура списка покупок"""
    keyboard = [
        [InlineKeyboardButton(text="✏️ Ручной ввод", callback_data="shopping_manual")],
        [InlineKeyboardButton(text="📋 Мои списки", callback_data="shopping_my")],
        [InlineKeyboardButton(text="◀️ В главное меню", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_shopping_lists_keyboard(lists):
    """Клавиатура со списками покупок"""
    keyboard = []
    for lst in lists:
        name = lst.get('list_name', 'Основной')
        count = len(lst.get('items', []))
        keyboard.append([
            InlineKeyboardButton(
                text=f"🛒 {name} ({count})",
                callback_data=f"shopping_view_{name}"
            )
        ])
    keyboard.append([
        InlineKeyboardButton(text="✏️ Ручной ввод", callback_data="shopping_manual")
    ])
    keyboard.append([
        InlineKeyboardButton(text="◀️ В главное меню", callback_data="main_menu")
    ])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_shopping_list_actions_keyboard(list_name: str):
    """Клавиатура просмотра конкретного списка покупок"""
    keyboard = [
        [
            InlineKeyboardButton(
                text="🗑 Очистить список",
                callback_data=f"shopping_clear_{list_name}"
            )
        ],
        [
            InlineKeyboardButton(text="📋 Мои списки", callback_data="shopping_my"),
            InlineKeyboardButton(text="◀️ В меню", callback_data="main_menu")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_holidays_keyboard():
    """Клавиатура праздничных подборок"""
    keyboard = [
        [InlineKeyboardButton(text="🎄 Новый год", callback_data="holiday_new_year")],
        [InlineKeyboardButton(text="🐣 Пасха", callback_data="holiday_easter")],
        [InlineKeyboardButton(text="❤️ День св. Валентина", callback_data="holiday_valentine")],
        [InlineKeyboardButton(text="🎃 Хэллоуин", callback_data="holiday_halloween")],
        [InlineKeyboardButton(text="🦃 День благодарения", callback_data="holiday_thanksgiving")],
        [InlineKeyboardButton(text="🎅 Рождество", callback_data="holiday_christmas")],
        [InlineKeyboardButton(text="◀️ В главное меню", callback_data="main_menu")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_rating_keyboard(meal_id: str):
    """Клавиатура для оценки рецепта"""
    keyboard = [
        [
            InlineKeyboardButton(text="⭐ 1", callback_data=f"stars_{meal_id}_1"),
            InlineKeyboardButton(text="⭐⭐ 2", callback_data=f"stars_{meal_id}_2"),
            InlineKeyboardButton(text="⭐⭐⭐ 3", callback_data=f"stars_{meal_id}_3")
        ],
        [
            InlineKeyboardButton(text="⭐⭐⭐⭐ 4", callback_data=f"stars_{meal_id}_4"),
            InlineKeyboardButton(text="⭐⭐⭐⭐⭐ 5", callback_data=f"stars_{meal_id}_5")
        ],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data=f"cancel_rate_{meal_id}")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_back_keyboard(callback_data: str = "main_menu",
                      text: str = "◀️ В главное меню"):
    """Одна кнопка возврата в меню."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=callback_data)]
    ])


def get_tips_keyboard():
    """Клавиатура раздела советов."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧠 Ещё совет", callback_data="another_tip")],
        [InlineKeyboardButton(text="◀️ В главное меню", callback_data="main_menu")],
    ])


def get_confirm_keyboard(action: str, data: str = ""):
    """Клавиатура подтверждения"""
    keyboard = [
        [
            InlineKeyboardButton(text="✅ Да", callback_data=f"confirm_{action}_{data}"),
            InlineKeyboardButton(text="❌ Нет", callback_data=f"cancel_{action}")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)