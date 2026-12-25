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
from bot.db.repos.repo_user import save_user
from bot.db.repos.repo_vacancies import add_vacancy_action
from bot.services.navigation import MENU, delete_message, remember_screen, reply_keyboard
from bot.services.to_hhApi import HHAPI, filters_to_params_hh_api
from bot.services.vacancy_ranking import (
    calculate_rating, load_details, load_rating_profile, rank_candidates,
)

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
    message: Message, state: FSMContext, target_index: int, vacancies: list,
):
    current_vac = vacancies[target_index]
    vac_data = await HHAPI.format_vacancies(
        current_vac, score=current_vac.get("calculated_score")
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


async def _load_page(session, http_session, tg_id, page, profile):
    """Загружает страницу и сортирует вакансии по рейтингу"""
    params = await filters_to_params_hh_api(tg_id, session, page=page)
    response = await HHAPI.search_vacancies(
        params, config.access_token.access_token, session, http_session, tg_id,
    )
    items = response.get("items", [])
    return rank_candidates(items, profile)


async def _next_matching(session, http_session, tg_id, page, profile,
                         vacancies, index):
    """Ищет следующую подходящую вакансию и считает рейтинг по полным данным"""
    while True:
        if index >= len(vacancies):
            page += 1
            items = await _load_page(session, http_session, tg_id, page, profile)
            if not items:
                return None, page
            known_ids = {str(vac["id"]) for vac in vacancies}
            vacancies.extend(vac for vac in items if str(vac["id"]) not in known_ids)
            if index >= len(vacancies):
                continue

        vacancy = vacancies[index]
        await load_details(vacancy, http_session)
        if calculate_rating(vacancy, profile).eligible:
            return index, page
        # Не оставляем отклонённую строгим фильтром карточку в истории
        vacancies.pop(index)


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
        profile = await load_rating_profile(session, tg_id)
        vacancies = await _load_page(session, http_session, tg_id, 0, profile)
        index, page = await _next_matching(
            session, http_session, tg_id, 0, profile, vacancies, 0,
        ) if vacancies else (None, 0)
        if index is None:
            await _finish(message, state, "🔎 По вашим фильтрам ничего не найдено\nПопробуйте изменить настройки поиска")
            return
        await render_vacancy_card(message, state, index, vacancies)
        await state.update_data(api_page=page, last_seen_index=index)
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

    profile = await load_rating_profile(session, tg_id)

    if action == PREV:
        if index == 0:
            await delete_message(message.bot, message.chat.id, message.message_id)
            return
        index -= 1
        await load_details(vacancies[index], http_session)
        calculate_rating(vacancies[index], profile)
        await render_vacancy_card(message, state, index, vacancies)
        return

    if action in {LIKE, SKIP}:
        current = vacancies[index]
        await load_details(current, http_session)
        skills = await HHAPI.get_key_skills(current.get("key_skills") or [])
        saved = await add_vacancy_action(session, tg_id, current, "like" if action == LIKE else "skip", skills)
        if saved:
            profile = await load_rating_profile(session, tg_id)
            # Не меняем порядок уже показанных карточек, чтобы «Назад» работал предсказуемо
            last_seen = max(index, data.get("last_seen_index", index))
            vacancies[last_seen + 1:] = rank_candidates(vacancies[last_seen + 1:], profile)

    index, page = await _next_matching(
        session, http_session, tg_id, data.get("api_page", 0), profile,
        vacancies, index + 1,
    )
    if index is None:
        await _finish(message, state, "✓ Вы просмотрели все вакансии по текущим фильтрам")
        return

    await render_vacancy_card(message, state, index, vacancies)
    await state.update_data(api_page=page, last_seen_index=max(index, data.get("last_seen_index", index)))
