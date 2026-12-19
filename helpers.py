import asyncio
import random
import re
import time
import os
from datetime import datetime, timedelta
from functools import wraps
from typing import Dict, List, Optional

import logging
import html
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, CallbackQuery

from culinary_api import CULINARY_TIPS, extract_youtube_id, format_youtube_url

logger = logging.getLogger(__name__)

# Кэш переводов: исходный текст -> перевод
_translation_cache: Dict[str, str] = {}

# Персистентный кэш переводов в БД проекта (core.db).
# По умолчанию подхватывается лениво; в тестах можно подменить через set_translation_db.
_translation_db = None
_translation_db_resolved = False

# Google Translate допускает ~5 запросов в секунду; держим ~2 запроса в секунду
# (пауза между стартами), чтобы не получать "You made too many requests".
_TRANSLATE_LOCK = asyncio.Lock()
_MIN_INTERVAL = 0.4
_last_request_ts = 0.0

# Одновременно в работе не больше двух запросов к переводчику.
_TRANSLATE_CONCURRENCY = 2
_TRANSLATE_SEMAPHORE: Optional[asyncio.Semaphore] = None
_TRANSLATE_SEMAPHORE_LOOP: Optional[asyncio.AbstractEventLoop] = None

# Один запрос и весь рецепт ограничены по времени, чтобы апдейт не завис.
_TRANSLATOR_TIMEOUT = 10.0
_RECIPE_TRANSLATE_BUDGET = 15.0
_TRANSLATE_ATTEMPTS = 3

# Если Google начал отдавать лимиты — временно переключаемся на MyMemory
_GOOGLE_COOLDOWN_SECONDS = 30 * 60
_google_cooldown_until = 0.0

# MyMemory ограничивает один запрос 500 символами (строго меньше),
# Google — ~5000. 450 — безопасный запас для MyMemory.
_GOOGLE_MAX_CHARS = 3500
_MYMEMORY_MAX_CHARS = 450
_BATCH_ITEM_LIMIT = 200
_BATCH_SEPARATOR = " ||| "

# Необязательный e-mail для MyMemory: увеличивает дневной лимит
_MYMEMORY_EMAIL = (os.getenv("MYMEMORY_EMAIL") or "").strip() or None


class TranslationUnavailable(RuntimeError):
    """deep-translator не установлен: перевод отключён до перезапуска."""


class TranslationDeadlineExceeded(RuntimeError):
    """Истёк общий дедлайн перевода: используем оригинальный текст."""


class TranslationTextTooLong(RuntimeError):
    """Текст не влезает в лимит активного переводчика."""


# Импорт deep_translator кэшируется: при отсутствии пакета не пробуем
# импортировать его заново на каждый кусок рецепта.
_translators: Optional[tuple] = None
_translator_import_error: Optional[str] = None


def _load_translators():
    global _translators, _translator_import_error
    if _translators is not None:
        return _translators
    if _translator_import_error is not None:
        raise TranslationUnavailable(_translator_import_error)
    try:
        from deep_translator import GoogleTranslator, MyMemoryTranslator
    except ImportError as e:
        # Сюда попадает и ModuleNotFoundError: запоминаем недоступность,
        # чтобы не повторять импорт на каждый кусок текста.
        _translator_import_error = str(e)
        logger.warning(
            "deep-translator недоступен (%s): перевод отключён, "
            "будет показан оригинальный текст.",
            e,
        )
        raise TranslationUnavailable(str(e)) from e
    _translators = (GoogleTranslator, MyMemoryTranslator)
    return _translators


def _remaining(deadline: Optional[float]) -> Optional[float]:
    if deadline is None:
        return None
    return deadline - time.monotonic()


def _deadline_exceeded(deadline: Optional[float]) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _mymemory_active() -> bool:
    """Активен ли сейчас запасной переводчик MyMemory."""
    return time.monotonic() < _google_cooldown_until


def _is_length_error(exc: Exception) -> bool:
    """Ошибка лимита длины от deep-translator/MyMemory — повторять бессмысленно."""
    if exc.__class__.__name__ in ("NotValidLength", "InvalidLength"):
        return True
    message = str(exc).lower()
    return (
        "text length" in message
        or "length need to be between" in message
        or "maximum 500" in message
        or "max 500" in message
        or "too long" in message
    )


def set_translation_db(db_obj) -> None:
    """Задаёт БД для персистентного кэша переводов (обычно core.db)."""
    global _translation_db, _translation_db_resolved
    _translation_db = db_obj
    _translation_db_resolved = True


def _get_translation_db():
    global _translation_db, _translation_db_resolved
    if _translation_db_resolved:
        return _translation_db
    _translation_db_resolved = True
    try:
        from core import db as core_db
        _translation_db = core_db
    except Exception:
        logger.warning(
            "Персистентный кэш переводов недоступен: используется только память",
            exc_info=True,
        )
    return _translation_db


def _load_persistent_translations(keys: List[str]) -> Dict[str, str]:
    db_obj = _get_translation_db()
    if db_obj is None or not keys:
        return {}
    try:
        stored = db_obj.get_translations(keys)
    except Exception:
        logger.debug("Не удалось прочитать кэш переводов из БД", exc_info=True)
        return {}
    return stored if isinstance(stored, dict) else {}


def _save_persistent_translations(entries: Dict[str, str]) -> None:
    db_obj = _get_translation_db()
    if db_obj is None or not entries:
        return
    try:
        db_obj.save_translations(entries)
    except Exception:
        logger.debug("Не удалось сохранить кэш переводов в БД", exc_info=True)


def _is_translatable(text: str) -> bool:
    if not text:
        return False
    stripped = text.strip()
    return bool(stripped) and stripped.lower() not in ('n/a', 'null')


def _cache_key(text: str, source_language: str) -> str:
    return f"{source_language}_{text}"


def _translate_google(text: str, source_language: str) -> str:
    GoogleTranslator, _ = _load_translators()
    return GoogleTranslator(source=source_language, target='ru').translate(text)


def _translate_mymemory(text: str, source_language: str) -> str:
    # MyMemory принимает меньше 500 символов; не отправляем заведомо
    # слишком длинный текст, чтобы не тратить сетевой вызов и ретраи.
    if len(text) > _MYMEMORY_MAX_CHARS:
        raise TranslationTextTooLong(
            f"MyMemory: текст длиной {len(text)} символов "
            f"превышает лимит {_MYMEMORY_MAX_CHARS}"
        )

    _, MyMemoryTranslator = _load_translators()
    source_code = {'en': 'en-US', 'ru': 'ru-RU'}.get(source_language, source_language)
    return MyMemoryTranslator(
        source=source_code, target='ru-RU', email=_MYMEMORY_EMAIL
    ).translate(text)


def _get_translate_semaphore() -> asyncio.Semaphore:
    global _TRANSLATE_SEMAPHORE, _TRANSLATE_SEMAPHORE_LOOP
    loop = asyncio.get_running_loop()
    if _TRANSLATE_SEMAPHORE is None or _TRANSLATE_SEMAPHORE_LOOP is not loop:
        _TRANSLATE_SEMAPHORE = asyncio.Semaphore(_TRANSLATE_CONCURRENCY)
        _TRANSLATE_SEMAPHORE_LOOP = loop
    return _TRANSLATE_SEMAPHORE


async def _acquire_translate_slot(
    deadline: Optional[float],
) -> asyncio.Semaphore:
    """Занимает слот переводчика, не дольше дедлайна."""
    semaphore = _get_translate_semaphore()
    remaining = _remaining(deadline)
    if remaining is None:
        await semaphore.acquire()
        return semaphore
    if remaining <= 0:
        raise TranslationDeadlineExceeded("Дедлайн перевода истёк")
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=remaining)
    except asyncio.TimeoutError as e:
        raise TranslationDeadlineExceeded("Дедлайн перевода истёк") from e
    return semaphore


async def _throttle_request(deadline: Optional[float]) -> None:
    """Держит паузу между стартами запросов к переводчику."""
    global _last_request_ts
    async with _TRANSLATE_LOCK:
        delay = _MIN_INTERVAL - (time.monotonic() - _last_request_ts)
        if delay > 0:
            remaining = _remaining(deadline)
            if remaining is not None:
                if remaining <= 0:
                    raise TranslationDeadlineExceeded("Дедлайн перевода истёк")
                if delay >= remaining:
                    await asyncio.sleep(remaining)
                    raise TranslationDeadlineExceeded("Дедлайн перевода истёк")
            await asyncio.sleep(delay)
        _last_request_ts = time.monotonic()


async def _run_translator(func, text: str, source_language: str,
                          deadline: Optional[float] = None) -> str:
    semaphore = await _acquire_translate_slot(deadline)
    try:
        await _throttle_request(deadline)

        timeout = _TRANSLATOR_TIMEOUT
        remaining = _remaining(deadline)
        if remaining is not None:
            if remaining <= 0:
                raise TranslationDeadlineExceeded("Дедлайн перевода истёк")
            timeout = min(timeout, remaining)

        loop = asyncio.get_running_loop()
        try:
            result = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: func(text, source_language)),
                timeout=timeout,
            )
        except asyncio.TimeoutError as e:
            raise TimeoutError(
                f"Переводчик не ответил за {timeout:.1f} с"
            ) from e
        return html.unescape(result) if result else result
    finally:
        semaphore.release()


async def _call_translator(text: str, source_language: str,
                           deadline: Optional[float] = None) -> str:
    """Перевод с ограничением частоты и запасным переводчиком."""
    global _google_cooldown_until

    if _translator_import_error is not None:
        raise TranslationUnavailable(_translator_import_error)

    if time.monotonic() >= _google_cooldown_until:
        try:
            result = await _run_translator(
                _translate_google, text, source_language, deadline
            )
            if result and result.strip():
                return result
        except (TranslationUnavailable, TranslationDeadlineExceeded):
            raise
        except Exception as e:
            _google_cooldown_until = time.monotonic() + _GOOGLE_COOLDOWN_SECONDS
            logger.warning(
                "Google Translate недоступен (%s). "
                "Переключаюсь на MyMemory на %s мин.",
                e, _GOOGLE_COOLDOWN_SECONDS // 60,
            )

    # MyMemory жёстко ограничен 500 символами. Если после переключения
    # с Google текст всё ещё длинный — сразу отдаём оригинал, без ретраев.
    if len(text) > _MYMEMORY_MAX_CHARS:
        raise TranslationTextTooLong(
            f"MyMemory не принимает текст длиннее {_MYMEMORY_MAX_CHARS} "
            f"символов (получено {len(text)})"
        )

    return await _run_translator(
        _translate_mymemory, text, source_language, deadline
    )


async def _translate_with_retry(text: str, source_language: str,
                                deadline: Optional[float] = None) -> str:
    """Перевод с повторами; при недоступности пакета/дедлайне — оригинал."""
    if _translator_import_error is not None:
        return text

    for attempt in range(_TRANSLATE_ATTEMPTS):
        if _deadline_exceeded(deadline):
            logger.info("Дедлайн перевода истёк, оставлен оригинальный текст")
            return text
        try:
            result = await _call_translator(text, source_language, deadline)
            if result and result.strip():
                return result
        except TranslationUnavailable:
            # Пакет не установлен — кэш уже выставлен, повторы не помогут.
            return text
        except TranslationDeadlineExceeded:
            return text
        except TranslationTextTooLong as e:
            # Длинный кусок при активном MyMemory: сразу оригинал, без sleep.
            logger.warning("Перевод пропущен: %s", e)
            return text
        except Exception as e:
            # Ошибка лимита длины не лечится повторами — сразу оригинал.
            if _is_length_error(e):
                logger.warning(
                    "Переводчик отклонил текст по длине (%s): оставлен оригинал",
                    e,
                )
                return text
            logger.warning(
                "Translation attempt %s/%s failed: %s",
                attempt + 1, _TRANSLATE_ATTEMPTS, e,
            )
            if attempt == _TRANSLATE_ATTEMPTS - 1:
                break
            pause = 1.0 * (attempt + 1)
            remaining = _remaining(deadline)
            if remaining is not None:
                if remaining <= 0:
                    return text
                pause = min(pause, remaining)
            await asyncio.sleep(pause)
    return text


def get_translation_fallback_status() -> str:
    """Короткий статус для индикатора, если перевод затянулся (> 2.5 с)."""
    if _translator_import_error is not None:
        return "⚠️ Переводчик недоступен — покажу оригинальный текст"
    if _mymemory_active():
        return "🔄 Google ограничил запросы — перевожу через MyMemory…"
    return "🔄 Перевод затянулся — пробую запасной переводчик (MyMemory)…"


def _batch_max_chars() -> int:
    """Подбираем размер пачки под активный переводчик."""
    if _mymemory_active():
        return _MYMEMORY_MAX_CHARS
    return _GOOGLE_MAX_CHARS


def _split_text(text: str, max_chars: int) -> List[str]:
    """Режем длинный текст по предложениям/строкам под лимит переводчика."""
    if len(text) <= max_chars:
        return [text]

    pieces = re.split(r'(?<=[.!?])\s+|\n+', text)
    chunks: List[str] = []
    current = ""

    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue

        if not current:
            current = piece
        elif len(current) + 1 + len(piece) <= max_chars:
            current += " " + piece
        else:
            chunks.append(current)
            current = piece

        while len(current) > max_chars:
            chunks.append(current[:max_chars].rstrip())
            current = current[max_chars:].lstrip()

    if current:
        chunks.append(current)
    return chunks


async def _translate_long_text(text: str, source_language: str,
                               deadline: Optional[float] = None) -> str:
    max_chars = _batch_max_chars()
    if len(text) <= max_chars:
        return await _translate_with_retry(text, source_language, deadline)

    parts = _split_text(text, max_chars)
    # Куски переводим параллельно, но не больше _TRANSLATE_CONCURRENCY сразу.
    translated_parts = await asyncio.gather(*(
        _translate_with_retry(part, source_language, deadline) for part in parts
    ))
    return "\n".join(translated_parts)


def _make_batches(items: List[str], max_chars: int) -> List[List[str]]:
    """Склеиваем короткие тексты в пачки, чтобы уложиться в лимиты запроса."""
    batches: List[List[str]] = []
    current: List[str] = []
    size = 0

    for item in items:
        extra = len(item) + (len(_BATCH_SEPARATOR) if current else 0)
        if current and size + extra > max_chars:
            batches.append(current)
            current = [item]
            size = len(item)
        else:
            current.append(item)
            size += extra

    if current:
        batches.append(current)
    return batches


async def translate_many(texts: List[str], source_language: str = 'en',
                         deadline: Optional[float] = None) -> List[str]:
    """Переводит список строк, минимизируя число запросов к переводчику.

    Кэш двухуровневый: память процесса + таблица translation_cache в БД
    (переживает перезапуск бота). При отсутствии deep-translator или
    истёкшем дедлайне возвращает оригинальные строки.
    """
    results = list(texts)

    pending: Dict[str, List[int]] = {}
    for index, text in enumerate(texts):
        if not _is_translatable(text):
            continue

        cached = _translation_cache.get(_cache_key(text, source_language))
        if cached is not None:
            results[index] = cached
        else:
            pending.setdefault(text, []).append(index)

    if not pending:
        return results

    # Проверяем сохранённые переводы в БД (ключ: язык + исходный текст).
    stored = _load_persistent_translations([
        _cache_key(text, source_language) for text in pending
    ])
    for text in list(pending):
        key = _cache_key(text, source_language)
        cached = stored.get(key)
        if cached:
            _translation_cache[key] = cached
            for index in pending.pop(text):
                results[index] = cached

    if not pending:
        return results

    if _translator_import_error is not None:
        return results

    # Длинные тексты (инструкции) переводим по одному, короткие — пакетом
    long_items = [t for t in pending if len(t) > _BATCH_ITEM_LIMIT or '\n' in t]
    long_set = set(long_items)
    short_items = [t for t in pending if t not in long_set]

    async def _translate_batch(batch: List[str]) -> List[str]:
        if len(batch) == 1:
            return [
                await _translate_with_retry(batch[0], source_language, deadline)
            ]

        joined = _BATCH_SEPARATOR.join(batch)
        translated = await _translate_with_retry(joined, source_language, deadline)
        parts = [p.strip() for p in re.split(r'\s*\|\|\|\s*', translated)]
        if len(parts) != len(batch):
            logger.warning(
                "Batch translation split mismatch (%s != %s), translating one by one",
                len(parts), len(batch),
            )
            return [
                await _translate_with_retry(item, source_language, deadline)
                for item in batch
            ]
        return parts

    fresh: Dict[str, str] = {}
    try:
        for text in long_items:
            if _deadline_exceeded(deadline):
                break
            translated = await _translate_long_text(text, source_language, deadline)
            for index in pending[text]:
                results[index] = translated
            if translated and translated.strip() and translated != text:
                key = _cache_key(text, source_language)
                _translation_cache[key] = translated
                fresh[key] = translated

        batches = _make_batches(short_items, _batch_max_chars())
        if batches and not _deadline_exceeded(deadline):
            # Пачки переводим параллельно, но семафор держит не больше 2 запросов.
            translated_batches = await asyncio.gather(*(
                _translate_batch(batch) for batch in batches
            ))
            for batch, translated_items in zip(batches, translated_batches):
                for original, translated in zip(batch, translated_items):
                    if not (translated and translated.strip()):
                        continue
                    for index in pending[original]:
                        results[index] = translated
                    # Оригинал не кэшируем как перевод: иначе сбой перевода
                    # закрепится в кэше.
                    if translated != original:
                        key = _cache_key(original, source_language)
                        _translation_cache[key] = translated
                        fresh[key] = translated
        return results
    finally:
        if fresh:
            _save_persistent_translations(fresh)


async def translate_text(text: str, source_language: str = 'en',
                         deadline: Optional[float] = None) -> str:
    if not _is_translatable(text):
        return text

    translated = await translate_many([text], source_language, deadline)
    return translated[0]


async def format_meal_details(meal: Dict, translate: bool = True) -> Dict[str, str]:
    youtube_url = meal.get('strYoutube', '')
    formatted_youtube_url = format_youtube_url(youtube_url) if youtube_url else ""

    # Общий бюджет времени на перевод всего рецепта (ингредиенты + карточка).
    deadline = (
        time.monotonic() + _RECIPE_TRANSLATE_BUDGET if translate else None
    )

    ingredient_pairs = []
    for i in range(1, 21):
        ing = meal.get(f"strIngredient{i}")
        mes = meal.get(f"strMeasure{i}")
        if ing and ing.strip():
            ingredient_pairs.append((ing.strip(), (mes or '').strip()))

    meal_name_raw = meal.get('strMeal') or ''
    instructions_raw = meal.get('strInstructions') or 'No instructions.'
    category_raw = meal.get('strCategory') or 'N/A'
    area_raw = meal.get('strArea') or 'N/A'

    if translate:
        # Один вызов translate_many на весь рецепт: ингредиенты и короткие поля
        # (название, категория, кухня) склеиваются в общую пачку запросов,
        # инструкция переводится длинным текстом. Экономит один сетевой вызов.
        flat: List[str] = []
        for ing, mes in ingredient_pairs:
            flat.append(ing)
            if mes:
                flat.append(mes)

        ingredients_count = len(flat)
        fields = [meal_name_raw, category_raw, area_raw]
        request_texts = flat + fields + [instructions_raw]

        try:
            translated = await translate_many(
                request_texts, 'en', deadline=deadline
            )
        except Exception:
            logger.exception("Не удалось перевести рецепт, оставлен оригинал")
            translated = request_texts

        flat_translated = translated[:ingredients_count]
        meal_name = translated[ingredients_count] or meal_name_raw
        category = translated[ingredients_count + 1]
        area = translated[ingredients_count + 2]
        instructions = translated[ingredients_count + 3]

        translator_iter = iter(flat_translated)
        translated_pairs = []
        for ing, mes in ingredient_pairs:
            ing_trans = next(translator_iter)
            mes_trans = next(translator_iter) if mes else ''
            translated_pairs.append((ing_trans, mes_trans))
    else:
        meal_name = meal_name_raw
        instructions = instructions_raw
        category = category_raw
        area = area_raw
        translated_pairs = ingredient_pairs

    ingredients = []
    for (ing_trans, mes_trans) in translated_pairs:
        part = f"- {ing_trans.strip()}"
        if mes_trans and mes_trans.strip():
            part += f" — {mes_trans.strip()}"
        ingredients.append(part)

    return {
        'name': meal_name,
        'category': category,
        'area': area,
        'instructions': instructions,
        'ingredients': ingredients,
        'time': meal.get('strTime', 'N/A'),
        'youtube': formatted_youtube_url,
        'youtube_raw': youtube_url,
        'has_youtube': bool(youtube_url),
        'source': meal.get('strSource', ''),
        'image': meal.get('strMealThumb', ''),
        'tags': meal.get('strTags', '')
    }


def get_cooking_time_emoji(minutes_str: str) -> str:
    try:
        minutes = int(minutes_str)
        if minutes <= 15:
            return "⚡"
        elif minutes <= 30:
            return "⏱️"
        elif minutes <= 60:
            return "🕒"
        else:
            return "🕰️"
    except Exception:
        return "⏱️"


def format_timer_message(minutes: int) -> str:
    now = datetime.now()
    end_time = now + timedelta(minutes=minutes)
    return (
        f"⏰ <b>Таймер установлен!</b>\n\n"
        f"⏱️ Время: {minutes} минут\n"
        f"🕐 Завершится в: {end_time.strftime('%H:%M')}\n"
        f"🔔 Я напомню вам, когда время выйдет!"
    )


def get_random_tip() -> str:
    return random.choice(CULINARY_TIPS)


# Пороги достижений: id -> (ключ статистики, порог)
_ACHIEVEMENT_THRESHOLDS = {
    'newbie': ('meals_viewed', 5),
    'chef': ('meals_viewed', 50),
    'foodie': ('favorites_count', 10),
    'explorer': ('searches_made', 10),
    'rater': ('ratings_count', 10),
    'timer_master': ('timers_count', 5),
    'holiday_expert': ('holiday_views_count', 6),
    'video_watcher': ('videos_opened', 5),
}


def check_achievements(db, user_id: int) -> List[str]:
    """Выдаёт достижения по порогам. Возвращает список новых id."""
    stats = db.get_user_stats(user_id)
    if not stats:
        return []

    current = set(db.get_user_achievements(user_id))
    granted: List[str] = []

    for achievement_id, (field, threshold) in _ACHIEVEMENT_THRESHOLDS.items():
        if achievement_id in current:
            continue
        if stats.get(field, 0) >= threshold:
            db.add_achievement(user_id, achievement_id)
            granted.append(achievement_id)

    # «Покупатель» считается по числу товаров во всех списках
    if 'shopper' not in current:
        total_items = sum(len(lst.get('items', [])) for lst in db.get_shopping_lists(user_id))
        if total_items >= 10:
            db.add_achievement(user_id, 'shopper')
            granted.append('shopper')

    return granted


def format_stats(stats: Dict) -> str:
    """
    Форматирование статистики пользователя
    """
    level = "👶 Новичок"
    meals_viewed = stats.get('meals_viewed', 0)

    if meals_viewed >= 100:
        level = "👨‍🍳 Шеф-повар"
    elif meals_viewed >= 50:
        level = "🍳 Повар"
    elif meals_viewed >= 20:
        level = "👨‍🍳 Ученик шефа"

    return (
        f"📊 <b>Ваша кулинарная статистика</b>\n\n"
        f"👤 Уровень: {html.escape(level)}\n"
        f"👁️ Просмотрено рецептов: {meals_viewed}\n"
        f"⭐ Избранное: {stats.get('favorites_count', 0)}\n"
        f"🔍 Поисков сделано: {stats.get('searches_made', 0)}\n"
        f"⏰ Использовано таймеров: {stats.get('timers_count', 0)}\n"
        f"🎬 Открыто YouTube видео: {stats.get('videos_opened', 0)}\n"
        f"📝 Оценено рецептов: {stats.get('ratings_count', 0)}\n"
        f"🎁 Праздничных подборок: {stats.get('holiday_views_count', 0)}\n"
        f"🧠 Получено советов: {stats.get('tips_received', 0)}\n\n"
        f"✨───────────────✨"
    )


def format_youtube_section(youtube_url: str) -> str:
    if not youtube_url:
        return ""
    video_id = extract_youtube_id(youtube_url)
    if video_id:
        short_url = f"https://youtu.be/{video_id}"
        # Возвращаем plain-text ссылку, без HTML-тегов, чтобы избежать ошибок парсинга
        return f"\n🎬 Видео-рецепт на YouTube:\n📺 {short_url}\n\nНажмите кнопку ниже, чтобы посмотреть видео-инструкцию! 👇"
    # Если ID не извлечён — возвращаем сам URL в безопасном виде (plain text)
    return f"\n🎬 Видео-рецепт:\n{youtube_url}"


async def _safe_answer(callback: CallbackQuery, text: Optional[str] = None) -> None:
    """Отвечает на callback, если он ещё не просрочен."""
    try:
        if text:
            await callback.answer(text)
        else:
            await callback.answer()
    except TelegramAPIError:
        pass


def safe_callback(func):
    @wraps(func)
    async def wrapper(callback: CallbackQuery, *args, **kwargs):
        try:
            return await func(callback, *args, **kwargs)
        except Exception as e:
            logger.exception(f"Callback handler error: {e}")
            # Только тост: просроченный callback не должен оставлять
            # постоянное сообщение в чате.
            await _safe_answer(callback, "Произошла ошибка. Попробуйте снова.")
    return wrapper


def safe_message(func):
    @wraps(func)
    async def wrapper(message: Message, *args, **kwargs):
        try:
            return await func(message, *args, **kwargs)
        except Exception as e:
            logger.exception(f"Message handler error: {e}")
            try:
                import ui
                await ui.notify(
                    message.chat.id,
                    "Произошла ошибка. Попробуйте снова.",
                    key="error",
                )
            except Exception:
                logger.debug("Не удалось показать сообщение об ошибке", exc_info=True)
    return wrapper
