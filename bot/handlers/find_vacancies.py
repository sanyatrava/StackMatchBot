from html import escape

import aiohttp
import structlog
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InputRichMessage, Message, ReplyKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import load_config
from bot.db.repos.repo_filters import get_user_filters
from bot.db.repos.repo_user import get_user, save_user
from bot.db.repos.repo_vacancies import add_vacancy_action
from bot.services.navigation import MENU, delete_message, remember_screen, reply_keyboard
from bot.services.to_hhApi import HHAPI, filters_to_params_hh_api

config = load_config()
logger = structlog.get_logger(__name__)
router = Router(name="find_vacancies")

LIKE = "❤️ Лайк"
SKIP = "❌ Скип"
PREV = "⬅️ Назад"
NEXT = "➡️ Далее"
CHANGE_FILTERS = "⚙️ Изменить фильтры"


class VacancySearch(StatesGroup):
    browsing = State()
    finished = State()


def get_vacancy_keyboard() -> ReplyKeyboardMarkup:
    """Собирает клавиатуру управления лентой"""
    return reply_keyboard([LIKE, SKIP], [PREV, NEXT], [MENU])


async def render_vacancy_card(
    message: Message, state: FSMContext, http_session: aiohttp.ClientSession,
    target_index: int, vacancies: list,
):
    current_vac = vacancies[target_index]
    vac_data = await HHAPI.format_vacancies(
        current_vac, score=current_vac.get("calculated_score", 0), http_session=http_session
    )
    page_info = f"Вакансия {target_index + 1} из {len(vacancies)}"
    url = escape(str(vac_data.get("url") or "https://hh.ru"), quote=True)
    rich_message = InputRichMessage(html=(
        vac_data["html_content"]
        + f"<footer>{page_info}</footer>"
        + f"<p><a href='{url}'>Открыть вакансию на hh.ru</a></p>"
    ))
    sent = await message.answer_rich(
        rich_message=rich_message, reply_markup=get_vacancy_keyboard(),
    )
    await remember_screen(message, sent, state)
    await state.update_data(current_index=target_index, vacancies=vacancies)
    return sent


async def _calculate_score(vacancy: dict, user, user_filters: dict) -> int:
    """Пересчитывает рейтинг по актуальным данным пользователя"""
    score = await HHAPI.personalize_score_safe(
        vacancy, user.skills or [], user.disliked or [], user.liked or [],
        user_filters=user_filters,
    )
    vacancy["calculated_score"] = score
    return score


async def _load_page(session, http_session, tg_id, page, user, user_filters):
    """Загружает страницу и сортирует вакансии по рейтингу"""
    params = await filters_to_params_hh_api(tg_id, session, page=page)
    response = await HHAPI.search_vacancies(
        params, config.access_token.access_token, session, http_session, tg_id,
    )
    items = response.get("items", [])
    matches = [vac for vac in items if await _calculate_score(vac, user, user_filters) != -999]
    matches.sort(key=lambda vac: vac["calculated_score"], reverse=True)
    return items, matches


async def _finish(message: Message, state: FSMContext, text: str):
    """Показывает экран завершения поиска с доступными действиями"""
    sent = await message.answer(text, reply_markup=reply_keyboard([CHANGE_FILTERS], [MENU]))
    await remember_screen(message, sent, state)
    await state.set_state(VacancySearch.finished)


@router.message(Command("finder"))
async def finder(
    message: Message, session: AsyncSession, http_session: aiohttp.ClientSession,
    state: FSMContext, tg_id: int | None = None,
):
    try:
        tg_id = tg_id or message.from_user.id
        await save_user(session, tg_id)
        user_filters = await get_user_filters(session, tg_id) or {}
        user = await get_user(session, tg_id)
        _, vacancies = await _load_page(session, http_session, tg_id, 0, user, user_filters)
        if not vacancies:
            await _finish(message, state, "🔎 По вашим фильтрам ничего не найдено\nПопробуйте изменить настройки поиска")
            return
        await render_vacancy_card(message, state, http_session, 0, vacancies)
        await state.update_data(api_page=0)
        await state.set_state(VacancySearch.browsing)
    except Exception:
        logger.exception("Ошибка при запуске поиска вакансий")
        await _finish(message, state, "Не удалось загрузить вакансии")


@router.message(VacancySearch.finished, F.text == CHANGE_FILTERS)
async def change_filters(message: Message, state: FSMContext, session: AsyncSession,
                         http_session: aiohttp.ClientSession):
    from bot.handlers.filters import show_filters

    await show_filters(message, state, session, http_session=http_session)


@router.message(VacancySearch.browsing, F.text.in_({LIKE, SKIP, PREV, NEXT}))
async def process_vacancy_action(
    message: Message, state: FSMContext, session: AsyncSession,
    http_session: aiohttp.ClientSession,
):
    data = await state.get_data()
    vacancies = data.get("vacancies", [])
    index = data.get("current_index", 0)
    tg_id = message.from_user.id
    action = message.text
    if not vacancies or not 0 <= index < len(vacancies):
        await _finish(message, state, "Лента закончилась")
        return

    user_filters = await get_user_filters(session, tg_id) or {}
    user = await get_user(session, tg_id)

    if action == PREV:
        if index == 0:
            await delete_message(message.bot, message.chat.id, message.message_id)
            return
        index -= 1
        await _calculate_score(vacancies[index], user, user_filters)
        await render_vacancy_card(message, state, http_session, index, vacancies)
        return

    if action in {LIKE, SKIP}:
        current = vacancies[index]
        full_data = await HHAPI.full_vacancy_id(
            current["id"], config.access_token.access_token, http_session,
        )
        saved = {**current, **full_data}
        skills = await HHAPI.get_key_skills(full_data.get("key_skills", []))
        await add_vacancy_action(session, tg_id, saved, "like" if action == LIKE else "skip", skills)
        await session.refresh(user, attribute_names=["skills", "disliked", "liked"])

    index += 1
    page = data.get("api_page", 0)
    while True:
        if index >= len(vacancies):
            page += 1
            items, matches = await _load_page(session, http_session, tg_id, page, user, user_filters)
            if not items:
                await _finish(message, state, "✓ Вы просмотрели все вакансии по текущим фильтрам")
                return
            # Сохраняем предыдущие страницы, чтобы кнопка «Назад» работала и после подгрузки.
            known_ids = {str(vac["id"]) for vac in vacancies}
            vacancies.extend(vac for vac in matches if str(vac["id"]) not in known_ids)
            if index >= len(vacancies):
                continue

        score = await _calculate_score(vacancies[index], user, user_filters)
        if score != -999:
            break
        index += 1

    await render_vacancy_card(message, state, http_session, index, vacancies)
    await state.update_data(api_page=page)
