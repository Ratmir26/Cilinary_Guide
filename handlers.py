import asyncio
import html
import logging
from typing import Dict, List, Optional, Tuple

from aiogram import F
from aiogram.enums import ChatAction
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.types import Message, CallbackQuery

import ui
from core import dp, db, bot, CulinaryState
from culinary_api import (
    fetch_all_categories,
    fetch_meals_by_category,
    fetch_meal_details,
    fetch_random_meal,
    search_meal_by_name,
    search_meals_by_letter,
    format_youtube_url,
    ACHIEVEMENTS,
    HOLIDAYS,
)
from keyboards import (
    get_main_menu_keyboard,
    get_category_keyboard,
    get_search_options_keyboard,
    get_meals_keyboard,
    get_meal_details_keyboard,
    get_favorites_keyboard,
    get_timer_keyboard,
    get_shopping_list_keyboard,
    get_shopping_lists_keyboard,
    get_shopping_list_actions_keyboard,
    get_holidays_keyboard,
    get_rating_keyboard,
    get_youtube_keyboard,
    get_back_keyboard,
    get_tips_keyboard,
)
from helpers import (
    format_meal_details,
    format_timer_message,
    get_random_tip,
    format_stats,
    format_youtube_section,
    get_translation_fallback_status,
    check_achievements,
    safe_callback,
    safe_message,
)

logger = logging.getLogger(__name__)

# Последний поисковый запрос/буква пользователя (для пагинации)
_last_search: Dict[int, str] = {}
_last_letter: Dict[int, str] = {}

# Куда возвращаться из рецепта: (тип, контекст, страница, callback «Назад»)
_return_screen: Dict[int, Tuple[str, Optional[str], int, str]] = {}

# Активные таймеры: id таймера -> задача; chat_id -> последний запущенный таймер
_timer_tasks: Dict[int, asyncio.Task] = {}
_last_timer: Dict[int, int] = {}

# Через сколько секунд перевода показать статус fallback-переводчика
_SLOW_TRANSLATION_DELAY = 2.5


# ======================= ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =======================

def _chat_id(callback: CallbackQuery) -> int:
    return callback.message.chat.id


def _remember_list(chat_id: int, kind: str, context: Optional[str],
                   page: int, back_callback: str) -> None:
    _return_screen[chat_id] = (kind, context, page, back_callback)


async def _notify_achievements(chat_id: int, user_id: int) -> None:
    """Проверяет пороги и сообщает о новых достижениях (временным сообщением)."""
    try:
        granted = check_achievements(db, user_id)
    except Exception:
        logger.exception("Ошибка проверки достижений для %s", user_id)
        return

    lines = []
    for achievement_id in granted:
        info = ACHIEVEMENTS.get(achievement_id)
        if info:
            lines.append(f"{info['name']} — {info['desc']}")

    if lines:
        await ui.notify(
            chat_id,
            "🏆 <b>Новое достижение!</b>\n\n" + "\n".join(lines),
            parse_mode="HTML",
            key="achievements",
        )


def _format_recipe_text(formatted: Dict, with_name: bool = True) -> str:
    """Собирает HTML-текст карточки рецепта."""
    youtube_section = format_youtube_section(formatted.get('youtube', ''))

    parts = []
    if with_name:
        parts.append(f"🥘 <b>{html.escape(formatted['name'])}</b>")
    parts.append(
        f"🏷️ {html.escape(formatted['category'])} | 🌍 {html.escape(formatted['area'])}"
    )
    parts.append(
        "📝 <b>Ингредиенты:</b>\n"
        + "\n".join(html.escape(i) for i in formatted['ingredients'])
    )
    parts.append(
        "📋 <b>Инструкция:</b>\n"
        + html.escape(formatted['instructions'][:1500])
    )
    if youtube_section.strip():
        parts.append(youtube_section.strip())

    return "\n\n".join(parts)


async def _send_chat_action(chat_id: int, action: str = ChatAction.TYPING) -> None:
    """Отправляет chat action, не ломая загрузку рецепта при ошибке."""
    try:
        await bot.send_chat_action(chat_id, action)
    except Exception:
        logger.debug(
            "Не удалось отправить chat action в чат %s", chat_id, exc_info=True
        )


async def _start_recipe_loading(chat_id: int, text: str = ui.LOADING_TEXT) -> None:
    """Сразу показывает transient-индикатор загрузки и chat action."""
    await ui.start_loading(chat_id, text)
    await _send_chat_action(chat_id, ChatAction.TYPING)


async def _slow_translation_status(chat_id: int) -> None:
    """Если перевод идёт дольше 2.5 с — один раз показывает статус fallback."""
    try:
        await asyncio.sleep(_SLOW_TRANSLATION_DELAY)
        text = (
            f"{ui.LOADING_TEXT}\n"
            f"{get_translation_fallback_status()}"
        )
        updated = await ui.update_transient(
            chat_id, ui.LOADING_KEY, text, ttl=ui.LOADING_TTL
        )
        if updated:
            await _send_chat_action(chat_id, ChatAction.TYPING)
    except asyncio.CancelledError:
        return
    except Exception:
        logger.debug("Не удалось обновить индикатор загрузки рецепта", exc_info=True)


async def _send_recipe(chat_id: int, user_id: int, meal: Dict,
                       loading_active: bool = False) -> None:
    """Показывает карточку рецепта: фото + текст с клавиатурой.

    Индикатор загрузки остаётся на экране до показа рецепта и удаляется
    сразу после него (или при ошибке).
    """
    if loading_active:
        # Индикатор уже показан (например, «Ищу случайное блюдо…»).
        await ui.start_loading(chat_id, ui.LOADING_TEXT)
    else:
        await _start_recipe_loading(chat_id, ui.LOADING_TEXT)

    slow_task = asyncio.create_task(_slow_translation_status(chat_id))
    try:
        # Таймер 2.5 с стартует вместе с переводом, а не с загрузкой по API.
        formatted = await format_meal_details(meal)

        title = f"🥘 <b>{html.escape(formatted['name'])}</b>"
        text = _format_recipe_text(formatted, with_name=not formatted.get('image'))
        kb = get_meal_details_keyboard(
            meal['idMeal'],
            db.is_favorite(user_id, meal['idMeal']),
            formatted['has_youtube'],
        )
        await ui.show_recipe(
            chat_id,
            formatted.get('image'),
            title,
            text,
            kb,
            keep_transient_key=ui.LOADING_KEY,
        )
    finally:
        slow_task.cancel()
        await ui.close_overlay(chat_id, key=ui.LOADING_KEY)


async def _send_random(chat_id: int, user_id: int) -> None:
    await _start_recipe_loading(chat_id, "🎲 Ищу случайное блюдо…")
    meal = await fetch_random_meal()
    if not meal:
        await ui.close_overlay(chat_id, key=ui.LOADING_KEY)
        await ui.notify(
            chat_id,
            "Не удалось получить блюдо. Попробуйте ещё раз.",
            reply_markup=get_back_keyboard(),
            key="error",
        )
        return

    db.add_to_history(user_id, meal['idMeal'], meal.get('strMeal') or '')
    # show_recipe удалит индикатор уже после показа нового рецепта.
    await _send_recipe(chat_id, user_id, meal, loading_active=True)
    await _notify_achievements(chat_id, user_id)


async def _fetch_holiday_meals(holiday_key: str) -> List[Dict]:
    """Собирает блюда праздничной подборки из валидных категорий."""
    data = HOLIDAYS.get(holiday_key)
    if not data:
        return []

    meals: List[Dict] = []
    seen = set()
    for category in data.get('categories', []):
        category_meals = await fetch_meals_by_category(category) or []
        for meal in category_meals:
            meal_id = meal.get('idMeal')
            if meal_id and meal_id not in seen:
                seen.add(meal_id)
                meals.append(meal)
    return meals


def _parse_page_callback(data: str):
    """Поддерживает новый формат pg|type|context|page и старый page_type_context_page."""
    if data.startswith("pg|"):
        parts = data.split("|", 3)
        if len(parts) == 4:
            return parts[1], parts[2], parts[3]
        return None

    if data.startswith("page_"):
        parts = data.split("_", 3)
        if len(parts) == 4:
            return parts[1], parts[2], parts[3]
    return None


async def _render_list(chat_id: int, user_id: int, kind: str,
                       context: Optional[str], page: int, back_callback: str,
                       source: Optional[Message] = None) -> None:
    """Показывает список: категория, поиск, буква, праздник или избранное."""
    if kind == "favorites":
        favorites = db.get_favorites(user_id)
        if not favorites:
            await ui.show_text(
                chat_id,
                "🌟 У вас пока нет избранных рецептов.",
                get_main_menu_keyboard(),
                source=source,
            )
            return
        await ui.show_text(
            chat_id,
            f"🌟 Ваше избранное\n\n📊 Сохранено рецептов: {len(favorites)}",
            get_favorites_keyboard(favorites, page),
            source=source,
        )
        _remember_list(chat_id, kind, context, page, back_callback)
        return

    title = "Блюда"
    parse_mode = None

    if kind == "cat":
        meals = await fetch_meals_by_category(context or "")
        title = f"🍽️ Блюда в категории {context}"
    elif kind == "holiday":
        meals = await _fetch_holiday_meals(context or "")
        title = f"{HOLIDAYS.get(context, {}).get('name', 'Праздничная подборка')}: выберите блюдо"
    elif kind == "search":
        query = _last_search.get(user_id) or ""
        if not query:
            await ui.show_text(
                chat_id,
                "🔍 Поиск устарел. Начните поиск заново.",
                get_main_menu_keyboard(),
                source=source,
            )
            return
        meals = await search_meal_by_name(query)
        title = f"🔍 Результаты по запросу «{html.escape(query)}»:"
        parse_mode = "HTML"
    elif kind == "letter":
        letter = _last_letter.get(user_id) or ""
        if not letter:
            await ui.show_text(
                chat_id,
                "🔡 Поиск устарел. Начните поиск заново.",
                get_main_menu_keyboard(),
                source=source,
            )
            return
        meals = await search_meals_by_letter(letter)
        title = f"🔡 Блюда на букву «{html.escape(letter)}»:"
        parse_mode = "HTML"
    else:
        await ui.show_text(
            chat_id,
            "Не удалось открыть список.",
            get_main_menu_keyboard(),
            source=source,
        )
        return

    if not meals:
        await ui.show_text(
            chat_id,
            "Не удалось загрузить список. Попробуйте ещё раз.",
            get_main_menu_keyboard(),
            source=source,
        )
        return

    kb = get_meals_keyboard(
        meals, context or "", page,
        page_type=kind, back_callback=back_callback,
    )
    await ui.show_text(chat_id, title, kb, parse_mode=parse_mode, source=source)
    _remember_list(chat_id, kind, context, page, back_callback)


# ======================= КОМАНДЫ =======================

@dp.message(CommandStart())
@safe_message
async def start_command(message: Message, state):
    await state.clear()
    chat_id = message.chat.id
    db.add_user(
        message.from_user.id,
        message.from_user.username or '',
        message.from_user.first_name or '',
    )
    await ui.reset(chat_id)
    await ui.show_text(
        chat_id,
        "Добро пожаловать в Culinary Guide!\n\n"
        "Здесь можно найти рецепт, сохранить его в избранное, "
        "собрать список покупок и поставить таймер.\n\n"
        "Выберите действие:",
        get_main_menu_keyboard(),
    )


@dp.message(Command("help"))
@safe_message
async def help_command(message: Message, state):
    await state.clear()
    await ui.show_text(
        message.chat.id,
        "Доступные команды:\n"
        "/random — случайное блюдо\n"
        "/tips — кулинарный совет\n"
        "/start — главное меню\n\n"
        "Поиск, избранное, праздники, покупки и таймер — в меню.",
        get_main_menu_keyboard(),
    )


@dp.message(Command("random"))
@safe_message
async def random_command(message: Message, state):
    await state.clear()
    await _send_random(message.chat.id, message.from_user.id)


@dp.message(Command("tips"))
@safe_message
async def tips_command(message: Message, state):
    await state.clear()
    tip = get_random_tip()
    db.update_user_stats(message.from_user.id, 'tips_received')
    await ui.show_text(message.chat.id, tip, get_tips_keyboard())


# ======================= ГЛАВНОЕ МЕНЮ =======================

@dp.callback_query(F.data == "main_menu")
@safe_callback
async def main_menu(callback: CallbackQuery):
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        "Главное меню:",
        get_main_menu_keyboard(),
        source=callback.message,
    )


@dp.callback_query(F.data == "main_categories")
@safe_callback
async def main_categories(callback: CallbackQuery):
    categories = await fetch_all_categories()
    if not categories:
        await callback.answer("Не удалось получить категории", show_alert=True)
        return
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        "🍽️ Выберите категорию:",
        get_category_keyboard(categories),
        source=callback.message,
    )


@dp.callback_query(F.data.startswith("cat_"))
@safe_callback
async def send_meals(callback: CallbackQuery):
    cat = callback.data[len("cat_"):]
    await callback.answer()
    await _render_list(
        _chat_id(callback), callback.from_user.id,
        "cat", cat, 0, "back_to_categories",
        source=callback.message,
    )


@dp.callback_query(F.data == "back_to_categories")
@safe_callback
async def back_to_categories(callback: CallbackQuery):
    categories = await fetch_all_categories()
    kb = get_category_keyboard(categories) if categories else get_main_menu_keyboard()
    await callback.answer()
    await ui.show_text(
        _chat_id(callback), "🍽️ Выберите категорию:", kb, source=callback.message
    )


# ======================= РЕЦЕПТ =======================

@dp.callback_query(F.data.startswith("meal_"))
@safe_callback
async def send_meal_details(callback: CallbackQuery):
    meal_id = callback.data[len("meal_"):]
    chat_id = _chat_id(callback)
    user_id = callback.from_user.id

    await callback.answer()
    # Индикатор и chat action — сразу при выборе блюда, ещё до запроса API.
    await _start_recipe_loading(chat_id, ui.LOADING_TEXT)

    meal = await fetch_meal_details(meal_id)
    if not meal:
        await ui.close_overlay(chat_id, key=ui.LOADING_KEY)
        await ui.notify(
            chat_id,
            "Не удалось получить рецепт. Попробуйте снова.",
            key="error",
        )
        return

    db.add_to_history(user_id, meal['idMeal'], meal.get('strMeal') or '')
    await _send_recipe(chat_id, user_id, meal, loading_active=True)
    await _notify_achievements(chat_id, user_id)


@dp.callback_query(F.data == "main_random")
@safe_callback
async def main_random(callback: CallbackQuery):
    await callback.answer()
    await _send_random(_chat_id(callback), callback.from_user.id)


@dp.callback_query(F.data == "back_to_list")
@safe_callback
async def back_to_list(callback: CallbackQuery):
    chat_id = _chat_id(callback)
    context = _return_screen.get(chat_id)
    await callback.answer()

    if not context:
        await ui.show_text(
            chat_id, "Главное меню:", get_main_menu_keyboard(), source=callback.message
        )
        return

    kind, name, page, back_callback = context
    await _render_list(
        chat_id, callback.from_user.id,
        kind, name, page, back_callback,
        source=callback.message,
    )


# ======================= ПОИСК =======================

@dp.callback_query(F.data == "main_search")
@safe_callback
async def main_search(callback: CallbackQuery):
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        "Выберите способ поиска:",
        get_search_options_keyboard(),
        source=callback.message,
    )


@dp.callback_query(F.data == "search_name")
@safe_callback
async def search_name(callback: CallbackQuery, state):
    await state.set_state(CulinaryState.waiting_for_query)
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        "🔤 Введите название блюда (латиницей), например: chicken",
        get_back_keyboard("main_search", "✖️ Отмена"),
        source=callback.message,
    )


@dp.message(StateFilter(CulinaryState.waiting_for_query))
@safe_message
async def process_search_query(message: Message, state):
    chat_id = message.chat.id
    user_id = message.from_user.id
    query = (message.text or "").strip()

    if len(query) < 2:
        await ui.delete_user_message(chat_id, message.message_id)
        await ui.notify(
            chat_id, "Введите хотя бы 2 символа.", key="search_hint"
        )
        return

    await state.clear()
    await ui.delete_user_message(chat_id, message.message_id)
    db.update_user_stats(user_id, 'searches_made')

    meals = await search_meal_by_name(query)
    if meals is None:
        await ui.show_text(
            chat_id,
            "Не удалось выполнить поиск. Проверьте связь и попробуйте снова.",
            get_main_menu_keyboard(),
        )
        await _notify_achievements(chat_id, user_id)
        return
    if not meals:
        await ui.show_text(
            chat_id,
            f"По запросу «{html.escape(query)}» ничего не найдено.\n"
            "Попробуйте другое название (на латинице).",
            get_main_menu_keyboard(),
            parse_mode="HTML",
        )
        await _notify_achievements(chat_id, user_id)
        return

    _last_search[user_id] = query
    await _render_list(
        chat_id, user_id, "search", "q", 0, "main_search"
    )
    await _notify_achievements(chat_id, user_id)


@dp.callback_query(F.data == "search_letter")
@safe_callback
async def search_letter(callback: CallbackQuery, state):
    await state.set_state(CulinaryState.waiting_for_letter)
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        "🔡 Введите первую букву названия (латиницей), например: c",
        get_back_keyboard("main_search", "✖️ Отмена"),
        source=callback.message,
    )


@dp.message(StateFilter(CulinaryState.waiting_for_letter))
@safe_message
async def process_search_letter(message: Message, state):
    chat_id = message.chat.id
    user_id = message.from_user.id
    letter = (message.text or "").strip()[:1]

    if not letter or not letter.isalpha():
        await ui.delete_user_message(chat_id, message.message_id)
        await ui.notify(chat_id, "Введите одну букву, например: c", key="search_hint")
        return

    await state.clear()
    await ui.delete_user_message(chat_id, message.message_id)
    db.update_user_stats(user_id, 'searches_made')

    meals = await search_meals_by_letter(letter)
    if meals is None:
        await ui.show_text(
            chat_id,
            "Не удалось выполнить поиск. Проверьте связь и попробуйте снова.",
            get_main_menu_keyboard(),
        )
        await _notify_achievements(chat_id, user_id)
        return
    if not meals:
        await ui.show_text(
            chat_id,
            f"На букву «{html.escape(letter)}» ничего не найдено.",
            get_main_menu_keyboard(),
            parse_mode="HTML",
        )
        await _notify_achievements(chat_id, user_id)
        return

    _last_letter[user_id] = letter
    await _render_list(
        chat_id, user_id, "letter", letter, 0, "main_search"
    )
    await _notify_achievements(chat_id, user_id)


# ======================= ИЗБРАННОЕ =======================

@dp.callback_query(F.data.startswith("fav_add_"))
@safe_callback
async def favorite_add(callback: CallbackQuery):
    meal_id = callback.data[len("fav_add_"):]
    if not meal_id:
        await callback.answer("Неверный рецепт", show_alert=True)
        return

    meal = await fetch_meal_details(meal_id)
    if not meal:
        await callback.answer("Рецепт недоступен", show_alert=True)
        return

    db.add_to_favorites(callback.from_user.id, meal_id, meal.get('strMeal') or meal_id)
    message_id = getattr(callback.message, "message_id", None)
    if message_id and await ui.is_screen_message(_chat_id(callback), message_id):
        try:
            await callback.message.edit_reply_markup(
                reply_markup=get_meal_details_keyboard(
                    meal_id, True, bool(meal.get('strYoutube'))
                )
            )
        except Exception:
            logger.warning("Не удалось обновить клавиатуру избранного для %s", meal_id)

    await callback.answer("Добавлено в избранное ⭐")
    await _notify_achievements(_chat_id(callback), callback.from_user.id)


@dp.callback_query(F.data.startswith("fav_remove_"))
@safe_callback
async def favorite_remove(callback: CallbackQuery):
    meal_id = callback.data[len("fav_remove_"):]
    if not meal_id:
        await callback.answer("Неверный рецепт", show_alert=True)
        return

    meal = await fetch_meal_details(meal_id)

    db.remove_from_favorites(callback.from_user.id, meal_id)
    message_id = getattr(callback.message, "message_id", None)
    # Если карточку не удалось получить, клавиатуру не пересобираем:
    # иначе из неё пропадёт кнопка YouTube.
    if meal is not None and message_id and await ui.is_screen_message(
        _chat_id(callback), message_id
    ):
        try:
            await callback.message.edit_reply_markup(
                reply_markup=get_meal_details_keyboard(
                    meal_id, False, bool(meal.get('strYoutube'))
                )
            )
        except Exception:
            logger.warning("Не удалось обновить клавиатуру избранного для %s", meal_id)

    await callback.answer("Удалено из избранного")


@dp.callback_query(F.data == "main_favorites")
@safe_callback
async def main_favorites(callback: CallbackQuery):
    await callback.answer()
    await _render_list(
        _chat_id(callback), callback.from_user.id,
        "favorites", None, 0, "main_menu",
        source=callback.message,
    )


@dp.callback_query(F.data.startswith("fav_page_"))
@safe_callback
async def fav_page_callback(callback: CallbackQuery):
    try:
        page = int(callback.data.split("_")[2])
    except (IndexError, ValueError):
        await callback.answer()
        return

    await callback.answer()
    await _render_list(
        _chat_id(callback), callback.from_user.id,
        "favorites", None, page, "main_menu",
        source=callback.message,
    )


# ======================= ПАГИНАЦИЯ СПИСКОВ =======================

@dp.callback_query(F.data.startswith("page_") | F.data.startswith("pg|"))
@safe_callback
async def page_callback(callback: CallbackQuery):
    parsed = _parse_page_callback(callback.data)
    if not parsed:
        await callback.answer("Неверные данные пагинации")
        return

    page_type, context_name, page_str = parsed
    try:
        new_page = int(page_str)
    except ValueError:
        await callback.answer("Неверный номер страницы")
        return

    back_callback = {
        "cat": "back_to_categories",
        "holiday": "main_holidays",
        "search": "main_search",
        "letter": "main_search",
    }.get(page_type)

    if back_callback is None:
        await callback.answer("Неизвестный тип списка")
        return

    await callback.answer()
    await _render_list(
        _chat_id(callback), callback.from_user.id,
        page_type, context_name, new_page, back_callback,
        source=callback.message,
    )


@dp.callback_query(F.data == "ignore")
@safe_callback
async def ignore_callback(callback: CallbackQuery):
    await callback.answer()


# ======================= ПРАЗДНИКИ =======================

@dp.callback_query(F.data == "main_holidays")
@safe_callback
async def main_holidays(callback: CallbackQuery):
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        "🎁 Праздничные подборки:",
        get_holidays_keyboard(),
        source=callback.message,
    )


@dp.callback_query(F.data.startswith("holiday_"))
@safe_callback
async def holiday_callback(callback: CallbackQuery):
    holiday_key = callback.data[len("holiday_"):]
    if holiday_key not in HOLIDAYS:
        await callback.answer("Подборка не найдена", show_alert=True)
        return

    db.add_holiday_view(callback.from_user.id, holiday_key)
    await callback.answer()
    await _render_list(
        _chat_id(callback), callback.from_user.id,
        "holiday", holiday_key, 0, "main_holidays",
        source=callback.message,
    )
    await _notify_achievements(_chat_id(callback), callback.from_user.id)


# ======================= ТАЙМЕР =======================

async def _timer_notify(chat_id: int, seconds: int, minutes: int, timer_id: int):
    try:
        await asyncio.sleep(seconds)
        # Не закрываем карточку, если её уже перехватил другой таймер.
        if _last_timer.get(chat_id) == timer_id:
            await ui.close_overlay(chat_id, key="timer")
        sent = await ui.notify(
            chat_id,
            f"🔔 Время вышло! Таймер на {minutes} минут.",
            ttl=ui.TIMER_TTL,
            key="timer_done",
        )
        if sent:
            db.mark_timer_notified(timer_id)
    except asyncio.CancelledError:
        return
    except Exception:
        logger.exception("Ошибка таймера %s", timer_id)
    finally:
        _timer_tasks.pop(timer_id, None)
        if _last_timer.get(chat_id) == timer_id:
            _last_timer.pop(chat_id, None)


async def resume_pending_timers():
    """Восстанавливает незавершённые таймеры после перезапуска."""
    overdue: Dict[int, List[Dict]] = {}

    for timer in db.get_pending_timers():
        remaining = int(timer['minutes']) * 60 - int(timer.get('elapsed') or 0)
        chat_id = timer.get('chat_id') or timer['user_id']

        # Слишком старые таймеры (старше суток после окончания) не спамим
        if remaining <= -86400:
            db.mark_timer_notified(timer['id'])
            continue

        if remaining <= 0:
            overdue.setdefault(chat_id, []).append(timer)
            continue

        task = asyncio.create_task(
            _timer_notify(chat_id, remaining, int(timer['minutes']), timer['id'])
        )
        _timer_tasks[timer['id']] = task
        _last_timer[chat_id] = timer['id']

    # Просроченные таймеры: одно сообщение на чат и пауза между чатами.
    for chat_id, timers in overdue.items():
        if len(timers) == 1:
            body = f"🔔 Время вышло! Таймер на {timers[0]['minutes']} минут."
        else:
            minutes = ", ".join(str(t['minutes']) for t in timers)
            body = f"🔔 Время вышло! Таймеры: {minutes} мин."
        sent = await ui.notify(
            chat_id, body, ttl=ui.TIMER_TTL, key="timer_done"
        )
        if sent:
            for timer in timers:
                db.mark_timer_notified(timer['id'])
        await asyncio.sleep(0.5)


@dp.callback_query(F.data == "main_timer")
@safe_callback
async def main_timer(callback: CallbackQuery):
    chat_id = _chat_id(callback)
    await callback.answer()
    await ui.close_overlay(chat_id, key="rating")
    await ui.overlay(
        chat_id,
        "⏰ Выберите таймер:",
        get_timer_keyboard(),
        key="timer",
    )


@dp.callback_query(F.data.startswith("timer_min_"))
@safe_callback
async def timer_start(callback: CallbackQuery):
    try:
        minutes = int(callback.data[len("timer_min_"):])
    except ValueError:
        await callback.answer("Неверное время")
        return

    chat_id = _chat_id(callback)
    timer_id = db.add_timer(callback.from_user.id, minutes, chat_id)
    await callback.answer()
    await ui.overlay(
        chat_id,
        format_timer_message(minutes),
        get_back_keyboard("timer_cancel", "✖️ Закрыть"),
        parse_mode="HTML",
        key="timer",
        ttl=minutes * 60 + 120,
    )
    task = asyncio.create_task(
        _timer_notify(chat_id, minutes * 60, minutes, timer_id)
    )
    _timer_tasks[timer_id] = task
    _last_timer[chat_id] = timer_id
    await _notify_achievements(chat_id, callback.from_user.id)


@dp.callback_query(F.data.startswith("timer_meal_"))
@safe_callback
async def timer_for_meal(callback: CallbackQuery):
    chat_id = _chat_id(callback)
    await callback.answer()
    await ui.close_overlay(chat_id, key="rating")
    await ui.overlay(
        chat_id,
        "⏰ Выберите время для таймера:",
        get_timer_keyboard(),
        key="timer",
    )


@dp.callback_query(F.data == "timer_cancel")
@safe_callback
async def timer_cancel(callback: CallbackQuery):
    chat_id = _chat_id(callback)
    timer_id = _last_timer.pop(chat_id, None)
    if timer_id is not None:
        task = _timer_tasks.pop(timer_id, None)
        if task and not task.done():
            task.cancel()
        try:
            db.mark_timer_notified(timer_id)
        except Exception:
            logger.exception("Не удалось отменить таймер %s", timer_id)
    await callback.answer("Таймер закрыт")
    await ui.close_overlay(chat_id, key="timer")


# ======================= СПИСОК ПОКУПОК =======================

@dp.callback_query(F.data == "main_shopping")
@safe_callback
async def main_shopping(callback: CallbackQuery):
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        "🛒 Список покупок:",
        get_shopping_list_keyboard(),
        source=callback.message,
    )


@dp.callback_query(F.data.startswith("shopping_"))
@safe_callback
async def shopping_callback(callback: CallbackQuery, state):
    action = callback.data[len("shopping_"):]
    chat_id = _chat_id(callback)
    user_id = callback.from_user.id

    if action == "manual":
        await state.set_state(CulinaryState.waiting_for_shopping)
        await callback.answer()
        await ui.show_text(
            chat_id,
            "✏️ Введите товары, каждый с новой строки:",
            get_back_keyboard("main_shopping", "✖️ Отмена"),
            source=callback.message,
        )
        return

    if action == "my":
        lists = db.get_shopping_lists(user_id)
        if not lists:
            await callback.answer()
            await ui.show_text(
                chat_id,
                "У вас нет списков покупок.\n"
                "Добавьте ингредиенты из рецепта или введите вручную.",
                get_shopping_list_keyboard(),
                source=callback.message,
            )
            return
        total = sum(len(lst.get('items', [])) for lst in lists)
        await callback.answer()
        await ui.show_text(
            chat_id,
            f"🛒 Ваши списки (позиций: {total}):",
            get_shopping_lists_keyboard(lists),
            source=callback.message,
        )
        return

    if action.startswith("view_"):
        list_name = action[len("view_"):]
        lists = db.get_shopping_lists(user_id)
        target = next((lst for lst in lists if lst['list_name'] == list_name), None)
        if not target:
            await callback.answer("Список не найден", show_alert=True)
            return

        items = target.get('items', [])
        text = f"🛒 {html.escape(list_name)}\n\n"
        if items:
            text += "\n".join(f"• {html.escape(item)}" for item in items)
        else:
            text += "Список пуст."
        await callback.answer()
        await ui.show_text(
            chat_id,
            text,
            get_shopping_list_actions_keyboard(list_name),
            parse_mode="HTML",
            source=callback.message,
        )
        return

    if action.startswith("clear_"):
        list_name = action[len("clear_"):]
        db.clear_shopping_list(user_id, list_name)
        await callback.answer("Список очищен")
        await ui.show_text(
            chat_id,
            f"🗑 Список «{html.escape(list_name)}» очищен.",
            get_shopping_list_keyboard(),
            parse_mode="HTML",
            source=callback.message,
        )
        return

    # shopping_{meal_id} — добавить ингредиенты рецепта
    meal_id = action
    await callback.answer("Добавляю ингредиенты…")

    meal = await fetch_meal_details(meal_id)
    if not meal:
        await ui.notify(chat_id, "Не удалось получить рецепт для списка покупок.", key="error")
        return

    formatted = await format_meal_details(meal)
    items = []
    for ingredient in formatted['ingredients']:
        name = ingredient.lstrip('- ').split(' — ')[0].strip()
        if name:
            items.append(name)

    db.add_to_shopping_list(user_id, items)
    await ui.notify(
        chat_id,
        f"🛒 Добавлено {len(items)} позиций в список покупок.",
        key="shopping_added",
    )
    await _notify_achievements(chat_id, user_id)


@dp.message(StateFilter(CulinaryState.waiting_for_shopping))
@safe_message
async def process_shopping_input(message: Message, state):
    chat_id = message.chat.id
    raw = message.text or ""
    items = [line.strip(" \t-—•*") for line in raw.splitlines()]
    items = [item for item in items if item]

    if not items:
        await ui.delete_user_message(chat_id, message.message_id)
        await ui.notify(
            chat_id,
            "Не увидел товаров. Введите каждый товар с новой строки.",
            key="shopping_hint",
        )
        return

    await state.clear()
    await ui.delete_user_message(chat_id, message.message_id)
    db.add_to_shopping_list(message.from_user.id, items)

    lists = db.get_shopping_lists(message.from_user.id)
    total = sum(len(lst.get('items', [])) for lst in lists)
    await ui.show_text(
        chat_id,
        f"✅ Добавлено позиций: {len(items)}.\n"
        f"Всего в списках: {total}.\n\n"
        "Посмотреть списки можно в разделе «Список покупок».",
        get_shopping_list_keyboard(),
    )
    await _notify_achievements(chat_id, message.from_user.id)


# ======================= СТАТИСТИКА / СОВЕТЫ / ДОСТИЖЕНИЯ =======================

@dp.callback_query(F.data == "main_stats")
@safe_callback
async def main_stats(callback: CallbackQuery):
    stats = db.get_user_stats(callback.from_user.id)
    text = format_stats(stats) if stats else "📊 Статистика недоступна"
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        text,
        get_back_keyboard(),
        parse_mode="HTML",
        source=callback.message,
    )


@dp.callback_query(F.data == "main_tips")
@safe_callback
async def main_tips(callback: CallbackQuery):
    tip = get_random_tip()
    db.update_user_stats(callback.from_user.id, 'tips_received')
    await callback.answer()
    await ui.show_text(
        _chat_id(callback), tip, get_tips_keyboard(), source=callback.message
    )


@dp.callback_query(F.data == "another_tip")
@safe_callback
async def another_tip(callback: CallbackQuery):
    tip = get_random_tip()
    db.update_user_stats(callback.from_user.id, 'tips_received')
    await callback.answer()
    await ui.show_text(
        _chat_id(callback), tip, get_tips_keyboard(), source=callback.message
    )


@dp.callback_query(F.data == "main_achievements")
@safe_callback
async def main_achievements(callback: CallbackQuery):
    achievements = db.get_user_achievements(callback.from_user.id)
    if not achievements:
        await callback.answer()
        await ui.show_text(
            _chat_id(callback),
            "🏆 У вас пока нет достижений.\n\n"
            "Смотрите рецепты, сохраняйте избранное, ищите блюда и готовьте — награды появятся.",
            get_main_menu_keyboard(),
            source=callback.message,
        )
        return

    text = "🏆 Ваши достижения:\n\n"
    for achievement_id in achievements:
        info = ACHIEVEMENTS.get(achievement_id)
        if info:
            text += f"{info['name']} — {info['desc']}\n"

    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        text,
        get_back_keyboard(),
        source=callback.message,
    )


# ======================= ОЦЕНКИ =======================

@dp.callback_query(F.data.startswith("rate_"))
@safe_callback
async def handle_rate_start(callback: CallbackQuery):
    meal_id = callback.data[len("rate_"):]
    chat_id = _chat_id(callback)
    await callback.answer()
    await ui.close_overlay(chat_id, key="timer")
    await ui.overlay(
        chat_id,
        "Оцените рецепт:",
        get_rating_keyboard(meal_id),
        key="rating",
        ttl=ui.RATING_TTL,
    )


@dp.callback_query(F.data.startswith("stars_"))
@safe_callback
async def handle_stars(callback: CallbackQuery):
    parts = callback.data.split("_")
    if len(parts) < 3:
        await callback.answer("Неверные данные оценки")
        return

    meal_id = parts[1]
    try:
        rating = int(parts[2])
    except ValueError:
        await callback.answer("Неверная оценка")
        return
    if rating < 1 or rating > 5:
        await callback.answer("Оценка должна быть от 1 до 5")
        return

    chat_id = _chat_id(callback)
    db.add_rating(callback.from_user.id, meal_id, rating)

    await ui.close_overlay(chat_id, message_id=callback.message.message_id)
    await callback.answer(f"Спасибо за оценку {rating}⭐")
    await _notify_achievements(chat_id, callback.from_user.id)


@dp.callback_query(F.data.startswith("cancel_rate_"))
@safe_callback
async def handle_cancel_rate(callback: CallbackQuery):
    await ui.close_overlay(
        _chat_id(callback), message_id=callback.message.message_id
    )
    await callback.answer("Оценка отменена")


# ======================= YOUTUBE =======================

@dp.callback_query(F.data.startswith("youtube_"))
@safe_callback
async def handle_youtube(callback: CallbackQuery):
    meal_id = callback.data[len("youtube_"):]
    meal = await fetch_meal_details(meal_id)
    if not meal:
        await callback.answer("Ошибка загрузки видео", show_alert=True)
        return

    url = format_youtube_url(meal.get('strYoutube') or '')
    await callback.answer()
    await ui.show_text(
        _chat_id(callback),
        f"🎬 Видео-рецепт:\n{url}",
        get_youtube_keyboard(url, meal_id),
        source=callback.message,
    )


@dp.callback_query(F.data.startswith("watched_video_"))
@safe_callback
async def handle_watched_video(callback: CallbackQuery):
    meal_id = callback.data[len("watched_video_"):]
    meal = await fetch_meal_details(meal_id)
    if meal and meal.get('strYoutube'):
        db.add_video_watch(callback.from_user.id, meal_id, meal.get('strYoutube'))

    chat_id = _chat_id(callback)
    await callback.answer("Отмечено как просмотренное")
    if meal:
        await _send_recipe(chat_id, callback.from_user.id, meal)
    else:
        await ui.show_text(
            chat_id, "Главное меню:", get_main_menu_keyboard(), source=callback.message
        )
    await _notify_achievements(chat_id, callback.from_user.id)


# ======================= FALLBACK =======================

@dp.message()
@safe_message
async def catch_all_messages(message: Message):
    # Не разрушаем текущий экран: показываем подсказку как временное сообщение.
    await ui.notify(
        message.chat.id,
        "Используйте меню или команды: /start, /help",
        get_main_menu_keyboard(),
        key="fallback",
    )
