import html

import aiohttp
import structlog
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InputRichMessage,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import load_config
from bot.db.repos.repo_vacancies import del_fav_vac_from_db, get_favorite_vac
from bot.db.repos.repo_user import save_user
from bot.services.to_hhApi import HHAPI
from bot.services.navigation import MENU, delete_message, remember_screen, reply_keyboard

config = load_config()

logger = structlog.get_logger(__name__)
router = Router(name="vacancies_history")


PREV = "⬅️ Назад"
NEXT = "➡️ Далее"
REMOVE = "🗑 Удалить"


class FavoriteView(StatesGroup):
    browsing = State()


async def _load_vacancy_data(
    vacancy_action, http_session: aiohttp.ClientSession | None
) -> dict:
    """Возвращает сохранённые данные вакансии или загружает их для старой записи"""
    data = dict(vacancy_action.vacancy_data or {})
    if data or not http_session:
        return data
    try:
        return await HHAPI.full_vacancy_id(
            vacancy_action.vacancy_id,
            config.access_token.access_token,
            http_session,
        )
    except Exception:
        logger.exception("Не удалось загрузить данные старой записи избранного")
        return {}


def _salary_text(data: dict) -> str:
    """Форматирует зарплату вакансии для карточки избранного"""
    salary = data.get("salary") or {}
    if not salary:
        return "не указана"
    salary_from = f"от {salary['from']}" if salary.get("from") else ""
    salary_to = f"до {salary['to']}" if salary.get("to") else ""
    return " ".join(part for part in (salary_from, salary_to, salary.get("currency", "")) if part)


def _favorite_html(index: int, vacancy_action, data: dict) -> str:
    """Собирает сворачиваемую карточку вакансии в избранном"""
    title = html.escape(str(data.get("name") or vacancy_action.vacancy_title or "Без названия"))
    company = html.escape(str((data.get("employer") or {}).get("name") or "Не указана"))
    area = html.escape(str((data.get("area") or {}).get("name") or "Не указан"))
    experience = html.escape(str((data.get("experience") or {}).get("name") or "Не указан"))
    salary = html.escape(_salary_text(data))
    description = data.get("description") or ""
    if not description:
        snippet = data.get("snippet") or {}
        description = " ".join(
            str(snippet.get(key) or "") for key in ("requirement", "responsibility")
        )
    description = html.escape(HHAPI.clean_html(description) or "Описание не сохранено")
    skills = data.get("key_skills") or []
    skills_text = ", ".join(
        html.escape(str(skill.get("name") if isinstance(skill, dict) else skill))
        for skill in skills
        if skill
    ) or "не указаны"
    saved_at = vacancy_action.created_at.strftime("%d.%m.%Y %H:%M")

    return (
            f"<h1>⭐ {title}</h1>"
            "<hr>"
            f"<p><b>Компания:</b> {company}</p>"
            f"<p>📍 <b>Город:</b> {area}</p>"
            f"<p>💰 <b>Зарплата:</b> {salary}</p>"
            "<details>"
            "<summary><b>Показать подробности</b></summary>"
            f"<p><b>Позиция в избранном:</b> {index}</p>"
            f"<p><b>Опыт:</b> {experience}</p>"
            f"<p><b>Ключевые навыки:</b> <code>{skills_text}</code></p>"
            "<blockquote>"
            "<details>"
            "<summary><b>Описание</b></summary>"
            f"<p>{description}</p>"
            "</details>"
            "</blockquote>"
            "</details>"
            f"<footer>Сохранено: {saved_at}</footer>"
        )



async def _show_favorite(
    message: Message, state: FSMContext, favorites: list, index: int,
    http_session: aiohttp.ClientSession | None,
):
    """Показывает одну карточку и клавиатуру навигации по избранному"""
    if not favorites:
        sent = await message.answer(
            "⭐ <b>Ваш список избранного пока пуст</b>\n"
            "Лайкайте вакансии в поиске, чтобы они появились здесь",
            parse_mode="HTML",
            reply_markup=reply_keyboard([MENU]),
        )
        await remember_screen(message, sent, state)
        await state.set_state(None)
        return
    index = min(max(index, 0), len(favorites) - 1)
    vacancy = favorites[index]
    data = await _load_vacancy_data(vacancy, http_session)
    url = html.escape(str(data.get("alternate_url") or vacancy.vacancy_url or "https://hh.ru"), quote=True)
    card = _favorite_html(index + 1, vacancy, data)
    card += f"<footer>{index + 1} из {len(favorites)}</footer>"
    card += f"<p><a href='{url}'>Открыть вакансию на hh.ru</a></p>"
    rows = []
    navigation = []
    if index > 0:
        navigation.append(PREV)
    if index + 1 < len(favorites):
        navigation.append(NEXT)
    if navigation:
        rows.append(navigation)
    rows.extend([[REMOVE], [MENU]])
    sent = await message.answer_rich(
        rich_message=InputRichMessage(html=card),
        reply_markup=reply_keyboard(*rows),
    )
    await remember_screen(message, sent, state)
    await state.update_data(favorite_index=index, favorite_id=vacancy.vacancy_id)
    await state.set_state(FavoriteView.browsing)


@router.message(Command("history"))
async def show_all_history_messages(
    message: Message, session: AsyncSession, state: FSMContext,
    tg_id: int | None = None, http_session: aiohttp.ClientSession | None = None,
):
    """Открывает первую сохранённую вакансию"""
    try:
        tg_id = tg_id or message.from_user.id
        await save_user(session, tg_id)
        favorites = await get_favorite_vac(session, tg_id)
        await _show_favorite(message, state, favorites, 0, http_session)
    except Exception:
        logger.exception("Не удалось загрузить избранное")
        sent = await message.answer(
            "<b>Не удалось загрузить избранное</b>",
            parse_mode="HTML", reply_markup=reply_keyboard([MENU]),
        )
        await remember_screen(message, sent, state)
        await state.set_state(None)


@router.message(FavoriteView.browsing, F.text.in_({PREV, NEXT, REMOVE}))
async def favorite_action(
    message: Message, session: AsyncSession, state: FSMContext,
    http_session: aiohttp.ClientSession,
):
    """Перелистывает избранное или удаляет текущую вакансию"""
    data = await state.get_data()
    tg_id = message.from_user.id
    index = data.get("favorite_index", 0)
    favorites = await get_favorite_vac(session, tg_id)
    current_id = data.get("favorite_id")
    index = next((i for i, vac in enumerate(favorites) if vac.vacancy_id == current_id), index)
    if message.text == REMOVE:
        if current_id and any(vac.vacancy_id == current_id for vac in favorites):
            await del_fav_vac_from_db(session, tg_id, current_id)
            favorites = await get_favorite_vac(session, tg_id)
    elif message.text == PREV:
        index -= 1
    elif message.text == NEXT:
        index += 1
    await _show_favorite(message, state, favorites, index, http_session)


@router.callback_query(F.data.startswith("forcedel_"))
async def delete_vac_from_history(callback: CallbackQuery, session: AsyncSession):
    """Поддерживает удаление с карточек, отправленных до обновления"""
    vacancy_id = callback.data.split("_", 1)[1]
    await del_fav_vac_from_db(session, callback.from_user.id, vacancy_id)
    await callback.answer("Удалено из избранного")
    await delete_message(callback.bot, callback.message.chat.id, callback.message.message_id)


@router.callback_query(F.data == "history_menu")
async def history_menu(callback: CallbackQuery, session: AsyncSession, state: FSMContext):
    """Возвращает в меню со старой карточки"""
    from bot.services.main_menu import send_main_menu

    await callback.answer()
    await send_main_menu(callback, session, state)
