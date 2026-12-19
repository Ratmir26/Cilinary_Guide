"""Менеджер сообщений-экранов.

Идея: в каждом чате есть ровно один активный экран (одно или несколько
сообщений) и набор временных (transient) сообщений — подтверждений,
уведомлений, оверлеев.  При показе нового экрана старый удаляется (или
редактируется на месте, если это одно текстовое сообщение), а временные
сообщения удаляются, чтобы чат не засорялся.
"""
import asyncio
import logging
import time
from typing import Dict, List, Optional

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions, Message

from core import bot, db

logger = logging.getLogger(__name__)

# Сколько живут служебные сообщения (секунды)
TRANSIENT_TTL = 90          # оверлеи: выбор таймера
RATING_TTL = 300            # оценка: чтобы успели поставить
NOTIFICATION_TTL = 300      # подтверждения действий, достижения
TIMER_TTL = 1800            # «время вышло»
LOADING_TTL = 120           # индикатор загрузки/поиска
LOADING_KEY = "loading"
LOADING_TEXT = "⏳ Загружаю рецепт..."

# (chat_id, message_id) -> задача автоудаления
_auto_delete_tasks: Dict[tuple, asyncio.Task] = {}
_locks: Dict[int, asyncio.Lock] = {}

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


# ======================= СЛУЖЕБНЫЕ =======================

def _lock(chat_id: int) -> asyncio.Lock:
    lock = _locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[chat_id] = lock
    return lock


def _normalize_markup(reply_markup) -> InlineKeyboardMarkup:
    """Пустая клавиатура нужна, чтобы при редактировании убрать старые кнопки."""
    if reply_markup is None:
        return InlineKeyboardMarkup(inline_keyboard=[])
    return reply_markup


def _load(chat_id: int) -> Dict:
    payload = db.get_ui_messages(chat_id) or {}
    screen = [
        item for item in payload.get("screen", [])
        if isinstance(item, dict) and item.get("id")
    ]
    transient = [
        item for item in payload.get("transient", [])
        if isinstance(item, dict) and item.get("id")
    ]
    return {"screen": screen, "transient": transient}


def _save(chat_id: int, payload: Dict) -> None:
    db.set_ui_messages(chat_id, payload)


def _cancel_auto_delete(chat_id: int, message_id: int) -> None:
    task = _auto_delete_tasks.pop((chat_id, message_id), None)
    if task and not task.done():
        task.cancel()


def _schedule_auto_delete(chat_id: int, message_id: int, ttl: int) -> None:
    _cancel_auto_delete(chat_id, message_id)

    async def worker():
        try:
            await asyncio.sleep(ttl)
            await delete_transient(chat_id, message_id, cancel_task=False)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.debug("Не удалось автоудалить сообщение %s", message_id, exc_info=True)
        finally:
            current = asyncio.current_task()
            if _auto_delete_tasks.get((chat_id, message_id)) is current:
                _auto_delete_tasks.pop((chat_id, message_id), None)

    _auto_delete_tasks[(chat_id, message_id)] = asyncio.create_task(worker())


async def _delete_safe(chat_id: int, message_id: int) -> None:
    """Удаляет сообщение, игнорируя «уже удалено» и старые сообщения."""
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramAPIError:
        pass
    except Exception:
        logger.debug("Ошибка удаления сообщения %s", message_id, exc_info=True)


async def _try_edit_text(chat_id: int, message_id: int, text: str,
                         reply_markup, parse_mode: Optional[str]) -> bool:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=_normalize_markup(reply_markup),
            parse_mode=parse_mode,
            link_preview_options=_NO_PREVIEW,
        )
        return True
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            return True
        return False
    except TelegramAPIError:
        return False
    except Exception:
        logger.debug("Не удалось изменить сообщение %s", message_id, exc_info=True)
        return False


async def _clear_transient_locked(chat_id: int, state: Dict,
                                  keep_key: Optional[str] = None) -> None:
    """Удаляет временные сообщения. Вызывать под _lock(chat_id).

    Карточка активного таймера (key="timer") не трогается: она живёт
    до закрытия или срабатывания таймера. keep_key позволяет сохранить
    индикатор загрузки до фактического показа нового экрана.
    """
    entries = list(state.get("transient") or [])
    if not entries:
        return

    def _keep(item: Dict) -> bool:
        key = item.get("key")
        return key == "timer" or (keep_key is not None and key == keep_key)

    kept = [item for item in entries if _keep(item)]
    to_delete = [item for item in entries if not _keep(item)]
    if not to_delete:
        return

    state["transient"] = kept
    _save(chat_id, state)

    for entry in to_delete:
        _cancel_auto_delete(chat_id, entry["id"])
        await _delete_safe(chat_id, entry["id"])


async def delete_user_message(chat_id: int, message_id: int) -> None:
    """Удаляет сообщение пользователя (например, введённый поисковый запрос)."""
    await _delete_safe(chat_id, message_id)


async def delete_transient(chat_id: int, message_id: int, cancel_task: bool = True) -> None:
    """Удаляет одно временное сообщение и убирает его из состояния."""
    async with _lock(chat_id):
        state = _load(chat_id)
        state["transient"] = [
            item for item in state["transient"] if item.get("id") != message_id
        ]
        _save(chat_id, state)
    if cancel_task:
        _cancel_auto_delete(chat_id, message_id)
    await _delete_safe(chat_id, message_id)


# ======================= ЭКРАНЫ =======================

async def reset(chat_id: int) -> None:
    """Полностью очищает экран и временные сообщения чата."""
    async with _lock(chat_id):
        state = _load(chat_id)
        message_ids = [item["id"] for item in state["screen"]]
        message_ids += [item["id"] for item in state["transient"]]
        _save(chat_id, {"screen": [], "transient": []})

    for message_id in message_ids:
        _cancel_auto_delete(chat_id, message_id)
    for message_id in message_ids:
        await _delete_safe(chat_id, message_id)


async def is_screen_message(chat_id: int, message_id: int) -> bool:
    """Проверяет, что сообщение принадлежит текущему экрану чата."""
    async with _lock(chat_id):
        return any(item["id"] == message_id for item in _load(chat_id)["screen"])


async def cleanup_after_restart() -> None:
    """Удаляет «висящие» служебные сообщения, оставшиеся с прошлого запуска.

    Экраны (меню, рецепт, список) не трогаем — с них можно продолжить работу.
    """
    for row in db.get_all_ui_messages():
        chat_id = row["chat_id"]
        payload = row["payload"] if isinstance(row.get("payload"), dict) else {}
        transient = payload.get("transient") or []
        if not transient:
            continue

        for item in transient:
            if isinstance(item, dict) and item.get("id"):
                await _delete_safe(chat_id, item["id"])

        payload["transient"] = []
        try:
            db.set_ui_messages(chat_id, payload)
        except Exception:
            logger.debug("Не удалось обновить ui_messages для чата %s", chat_id, exc_info=True)


async def show_text(chat_id: int, text: str, reply_markup=None,
                    parse_mode: Optional[str] = None,
                    source: Optional[Message] = None) -> Optional[int]:
    """Показывает текстовый экран.

    Если текущий экран — одно текстовое сообщение, оно редактируется на месте.
    Иначе старый экран удаляется и отправляется новое сообщение.
    """
    source_id = getattr(source, "message_id", None) if source is not None else None
    failed = False

    async with _lock(chat_id):
        state = _load(chat_id)
        await _clear_transient_locked(chat_id, state)

        screen = state["screen"]
        tracked_ids = {item["id"] for item in screen}

        # 1. Текущий экран — одно текстовое сообщение: правим его.
        if len(screen) == 1 and screen[0].get("kind") == "text":
            message_id = screen[0]["id"]
            if await _try_edit_text(chat_id, message_id, text, reply_markup, parse_mode):
                state["screen"] = [{"id": message_id, "kind": "text"}]
                _save(chat_id, state)
                if source_id and source_id not in tracked_ids:
                    await _delete_safe(chat_id, source_id)
                return message_id
            # Не удаляем сразу: старый экран уберём только после успешной отправки.

        # 2. Экрана нет — пробуем «усыновить» сообщение, с которого нажали кнопку.
        if not state["screen"] and source_id:
            if await _try_edit_text(chat_id, source_id, text, reply_markup, parse_mode):
                state["screen"] = [{"id": source_id, "kind": "text"}]
                _save(chat_id, state)
                return source_id

        # 3. Отправляем новый экран и только потом удаляем старый
        #    (например, рецепт из фото + текста).
        old_ids = [item["id"] for item in state["screen"]]
        try:
            sent = await bot.send_message(
                chat_id,
                text,
                reply_markup=_normalize_markup(reply_markup),
                parse_mode=parse_mode,
                link_preview_options=_NO_PREVIEW,
            )
        except TelegramAPIError:
            logger.exception("Не удалось отправить экран в чат %s", chat_id)
            _save(chat_id, state)
            failed = True
        else:
            state["screen"] = [{"id": sent.message_id, "kind": "text"}]
            _save(chat_id, state)
            for message_id in old_ids:
                await _delete_safe(chat_id, message_id)
            if source_id and source_id not in tracked_ids and source_id != sent.message_id:
                await _delete_safe(chat_id, source_id)

    if failed:
        # notify берёт тот же _lock, поэтому только после выхода из него.
        await notify(chat_id, "Не удалось показать экран. Попробуйте ещё раз.", key="error")
        return None

    return sent.message_id


async def show_recipe(chat_id: int, photo: Optional[str], title: str, text: str,
                      reply_markup=None, parse_mode: str = "HTML",
                      keep_transient_key: Optional[str] = None) -> Optional[int]:
    """Показывает карточку рецепта: фото (если есть) + текст с кнопками.

    Новый экран отправляется до удаления старого; если текст не ушёл,
    отправленное фото удаляется, а старый экран остаётся на месте.
    keep_transient_key (например, индикатор загрузки) удаляется уже
    после показа рецепта, чтобы он не исчезал во время отправки.
    """
    failed = False

    async with _lock(chat_id):
        state = _load(chat_id)
        await _clear_transient_locked(chat_id, state, keep_key=keep_transient_key)

        old_ids = [item["id"] for item in state["screen"]]
        messages: List[Dict] = []

        if photo:
            try:
                sent_photo = await bot.send_photo(
                    chat_id, photo=photo, caption=title, parse_mode=parse_mode
                )
                messages.append({"id": sent_photo.message_id, "kind": "photo"})
            except TelegramAPIError:
                logger.warning("Не удалось отправить фото рецепта в чат %s", chat_id)

        body = text if messages else f"{title}\n\n{text}"
        try:
            sent_text = await bot.send_message(
                chat_id,
                body,
                reply_markup=_normalize_markup(reply_markup),
                parse_mode=parse_mode,
                link_preview_options=_NO_PREVIEW,
            )
        except TelegramAPIError:
            logger.exception("Не удалось отправить текст рецепта в чат %s", chat_id)
            # Убираем уже отправленное фото; старый экран не трогаем.
            for item in messages:
                await _delete_safe(chat_id, item["id"])
            failed = True
        else:
            messages.append({"id": sent_text.message_id, "kind": "recipe_text"})
            state["screen"] = messages
            _save(chat_id, state)
            for message_id in old_ids:
                await _delete_safe(chat_id, message_id)

    if keep_transient_key:
        await close_overlay(chat_id, key=keep_transient_key)

    if failed:
        await notify(chat_id, "Не удалось показать рецепт. Попробуйте ещё раз.", key="error")
        return None

    return messages[-1]["id"] if messages else None


# ======================= ВРЕМЕННЫЕ СООБЩЕНИЯ =======================

async def notify(chat_id: int, text: str, reply_markup=None,
                 parse_mode: Optional[str] = None,
                 ttl: int = NOTIFICATION_TTL,
                 key: Optional[str] = None) -> Optional[int]:
    """Отправляет служебное сообщение, которое само исчезнет по TTL."""
    async with _lock(chat_id):
        state = _load(chat_id)

        if key is not None:
            old = [item for item in state["transient"] if item.get("key") == key]
            if old:
                state["transient"] = [
                    item for item in state["transient"] if item.get("key") != key
                ]
                _save(chat_id, state)
                for item in old:
                    _cancel_auto_delete(chat_id, item["id"])
                    await _delete_safe(chat_id, item["id"])

        try:
            sent = await bot.send_message(
                chat_id,
                text,
                reply_markup=_normalize_markup(reply_markup),
                parse_mode=parse_mode,
                link_preview_options=_NO_PREVIEW,
            )
        except TelegramAPIError:
            logger.exception("Не удалось отправить уведомление в чат %s", chat_id)
            return None

        state["transient"].append({
            "id": sent.message_id,
            "key": key,
            "expires": time.time() + ttl,
        })
        _save(chat_id, state)

    _schedule_auto_delete(chat_id, sent.message_id, ttl)
    return sent.message_id


async def overlay(chat_id: int, text: str, reply_markup=None,
                  parse_mode: Optional[str] = None,
                  ttl: int = TRANSIENT_TTL,
                  key: str = "overlay") -> Optional[int]:
    """Показывает временный оверлей (оценка, таймер) поверх экрана.

    Оверлей с тем же ключом переиспользуется: текст меняется на месте.
    """
    message_id: Optional[int] = None

    async with _lock(chat_id):
        state = _load(chat_id)
        existing = next(
            (item for item in state["transient"] if item.get("key") == key), None
        )

        if existing is not None:
            old_id = existing["id"]
            _cancel_auto_delete(chat_id, old_id)
            unchanged = (
                existing.get("text") == text
                and reply_markup is None
                and parse_mode is None
            )
            if unchanged or await _try_edit_text(
                chat_id, old_id, text, reply_markup, parse_mode
            ):
                existing["text"] = text
                existing["expires"] = time.time() + ttl
                _save(chat_id, state)
                message_id = old_id
            else:
                state["transient"] = [
                    item for item in state["transient"] if item.get("id") != old_id
                ]
                _save(chat_id, state)
                await _delete_safe(chat_id, old_id)

        if message_id is None:
            try:
                sent = await bot.send_message(
                    chat_id,
                    text,
                    reply_markup=_normalize_markup(reply_markup),
                    parse_mode=parse_mode,
                    link_preview_options=_NO_PREVIEW,
                )
            except TelegramAPIError:
                logger.exception("Не удалось отправить оверлей в чат %s", chat_id)
                return None

            message_id = sent.message_id
            state["transient"].append({
                "id": message_id,
                "key": key,
                "text": text,
                "expires": time.time() + ttl,
            })
            _save(chat_id, state)

    _schedule_auto_delete(chat_id, message_id, ttl)
    return message_id


async def start_loading(chat_id: int, text: str = LOADING_TEXT,
                        key: str = LOADING_KEY,
                        ttl: int = LOADING_TTL) -> Optional[int]:
    """Показывает transient-индикатор загрузки (или обновляет его текст)."""
    return await overlay(chat_id, text, key=key, ttl=ttl)


async def update_transient(chat_id: int, key: str, text: str,
                           reply_markup=None,
                           parse_mode: Optional[str] = None,
                           ttl: int = LOADING_TTL) -> bool:
    """Обновляет текст уже показанного transient-сообщения по ключу.

    Если сообщения с таким ключом уже нет (например, индикатор удалён
    после показа рецепта), новое сообщение НЕ создаётся.
    """
    message_id: Optional[int] = None

    async with _lock(chat_id):
        state = _load(chat_id)
        existing = next(
            (item for item in state["transient"] if item.get("key") == key), None
        )
        if existing is None:
            return False

        unchanged = (
            existing.get("text") == text
            and reply_markup is None
            and parse_mode is None
        )
        if not unchanged and not await _try_edit_text(
            chat_id, existing["id"], text, reply_markup, parse_mode
        ):
            return False

        existing["text"] = text
        existing["expires"] = time.time() + ttl
        _save(chat_id, state)
        message_id = existing["id"]

    _schedule_auto_delete(chat_id, message_id, ttl)
    return True


async def close_overlay(chat_id: int, message_id: Optional[int] = None,
                        key: Optional[str] = None) -> None:
    """Закрывает оверлей по id или по ключу."""
    targets: List[Dict] = []

    async with _lock(chat_id):
        state = _load(chat_id)
        for item in state["transient"]:
            if message_id is not None and item.get("id") == message_id:
                targets.append(item)
            elif key is not None and item.get("key") == key:
                targets.append(item)

        if targets:
            target_ids = {item["id"] for item in targets}
            state["transient"] = [
                item for item in state["transient"] if item["id"] not in target_ids
            ]
            _save(chat_id, state)

    for item in targets:
        _cancel_auto_delete(chat_id, item["id"])
        await _delete_safe(chat_id, item["id"])

    if message_id is not None and not any(item["id"] == message_id for item in targets):
        await _delete_safe(chat_id, message_id)
