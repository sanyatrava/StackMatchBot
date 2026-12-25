"""Общий сервис рейтинга для ленты и ежедневной подборки."""

import asyncio

import aiohttp
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import load_config
from bot.db.repos.repo_filters import get_user_filters
from bot.db.repos.repo_vacancies import get_rating_reactions
from bot.domain.search_filters import SearchFilters
from bot.domain.vacancy_rating import Rating, RatingProfile, rate_vacancy
from bot.services.to_hhApi import HHAPI

logger = structlog.get_logger(__name__)
config = load_config()
DAILY_CANDIDATES = 20


async def load_rating_profile(session: AsyncSession, tg_id: int) -> RatingProfile:
    """Собирает профиль из явных фильтров и истории реакций"""
    raw = await get_user_filters(session, tg_id) or {}
    raw = dict(raw)
    if "user_tech_stack" not in raw:
        raw["user_tech_stack"] = raw.get("stack", [])
    if "strict_stack_filter" not in raw:
        raw["strict_stack_filter"] = raw.get("stack_strict", False)
    return RatingProfile(SearchFilters.from_dict(raw), await get_rating_reactions(session, tg_id))


async def load_details(vacancy: dict, http_session: aiohttp.ClientSession) -> None:
    """Загружает данные вакансии один раз на время поисковой сессии"""
    if vacancy.get("_details_loaded") or not vacancy.get("id") or http_session is None:
        return
    try:
        full_data = await HHAPI.full_vacancy_id(
            vacancy["id"], config.access_token.access_token, http_session,
        )
        vacancy.update(full_data)
        vacancy["_details_loaded"] = True
    except Exception:
        logger.warning("Не удалось загрузить данные для рейтинга", vacancy_id=vacancy["id"])


def calculate_rating(vacancy: dict, profile: RatingProfile, *, preliminary: bool = False) -> Rating:
    """Пересчитывает рейтинг по текущему профилю и сохраняет процент в карточке"""
    rating = rate_vacancy(vacancy, profile, check_strict=not preliminary)
    vacancy["calculated_score"] = rating.percent
    return rating


def _sort_key(vacancy: dict) -> int:
    percent = vacancy.get("calculated_score")
    return percent if percent is not None else -1


def rank_candidates(vacancies: list[dict], profile: RatingProfile) -> list[dict]:
    """Ранжирует кандидатов по кратким данным, не отбрасывая их по строгому стеку"""
    for vacancy in vacancies:
        calculate_rating(vacancy, profile, preliminary=True)
    return sorted(vacancies, key=_sort_key, reverse=True)


async def select_daily_vacancies(vacancies: list[dict], profile: RatingProfile,
                                 http_session: aiohttp.ClientSession) -> list[dict]:
    """Проверяет полный рейтинг до 20 лучших кандидатов, максимум 4 запроса одновременно"""
    candidates = rank_candidates(vacancies, profile)[:DAILY_CANDIDATES]
    semaphore = asyncio.Semaphore(4)

    async def enrich(vacancy: dict) -> dict | None:
        async with semaphore:
            await load_details(vacancy, http_session)
        rating = calculate_rating(vacancy, profile)
        if not rating.eligible:
            return None
        return {key: value for key, value in vacancy.items() if not key.startswith("_")}

    results = await asyncio.gather(*(enrich(vacancy) for vacancy in candidates))
    return sorted((vacancy for vacancy in results if vacancy is not None),
                  key=_sort_key, reverse=True)[:5]
