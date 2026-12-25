import html
import re
from typing import Any
import structlog
import aiohttp
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import load_config
from bot.db.repos.repo_filters import get_user_filters
from bot.db.repos.repo_vacancies import get_viewed_vacancy_ids
from bot.domain.search_filters import SearchFilters
from bot.services.city_mapper import CityMapper


logger = structlog.get_logger(__name__)

config = load_config()


# Маппинг для опыта работы
EXPERIENCE_MAP = {
    "Без опыта": "noExperience",
    "от 1 до 3": "between1And3",
    "от 3 до 6": "between3And6",
    "Более 6": "moreThan6",
}

# Маппинг для графика работы
SCHEDULE_MAP = {
    "Сменный": "shift",
    "Удалённо": "remote",
    "Гибкий": "flexible",
    "Полный день": "fullDay",
    "Вахта": "flyInFlyOut",
}

# Маппинг для формата работы
WORKFORMAT_MAP = {
    "Удалённо": "remote",
    "На месте работодателя": "office",
    "Гибрид": "hybrid",
    "Разъездной": "mobile",
}


async def filters_to_params_hh_api(tg_id: int, session: AsyncSession, page: int = 0):
    flt = SearchFilters.from_dict(await get_user_filters(session, tg_id))
    return flt.to_hh_params(page=page, area_of=CityMapper.get_city_id)


class HHAPI:
    BASE_URL = "https://api.hh.ru"

    @staticmethod
    def clean_html(text: str) -> str:
        if not text:
            return ""
        text = re.sub(r"<[^>]+>", "", text)
        return re.sub(r"\s+", " ", text).strip()


    @staticmethod
    async def format_vacancies(
        vac: dict, score: int | None = None, http_session: aiohttp.ClientSession = None
    ) -> dict:
        id_vac = vac.get("id")

        clean_description = "Описание пока недоступно"
        salary_str = "не указана"
        it_badge = ""
        skills_text = "<i>не указаны</i>"
        full_data = vac
        snippet = vac.get("snippet") or {}
        snippet_text = " ".join(
            str(snippet.get(key) or "") for key in ("requirement", "responsibility")
        ).strip()
        if snippet_text:
            clean_description = HHAPI.clean_html(snippet_text)
        if id_vac and http_session and not vac.get("_details_loaded"):
            try:
                full_data = {**vac, **await HHAPI.full_vacancy_id(
                    id_vac, config.access_token.access_token, http_session
                )}
            except Exception:
                logger.warning("Не удалось загрузить описание вакансии", vacancy_id=id_vac)

        full_description = HHAPI.clean_html(full_data.get("description") or "")
        if full_description:
            clean_description = full_description
        salary_data = full_data.get("salary")
        if salary_data:
            sal_from = f"от {salary_data['from']}" if salary_data.get("from") else ""
            sal_to = f"до {salary_data['to']}" if salary_data.get("to") else ""
            salary_str = f"{sal_from} {sal_to} {salary_data.get('currency', '')}".strip()

        it_badge = " <mark>IT</mark>" if (full_data.get("employer") or {}).get(
            "accredited_it_employer"
        ) else ""
        raw_skills = full_data.get("key_skills") or []
        key_skills_list = [item["name"] for item in raw_skills if item.get("name")]
        if key_skills_list:
            skills_text = ", ".join(
                f"<code>{html.escape(str(skill))}</code>" for skill in key_skills_list
            )

        # Собираем современный ИТ-шаблон с поддержкой тегов раскрытия <details>
        title = html.escape(str(vac.get("name") or "Без названия"))
        company = html.escape(str((vac.get("employer") or {}).get("name") or "Не указана"))
        area = html.escape(str((vac.get("area") or {}).get("name") or "Не указан"))
        experience = html.escape(str((vac.get("experience") or {}).get("name") or "Не указан"))
        description = html.escape(clean_description)
        rating_text = f"{score}%" if score is not None else "недостаточно данных"
        html_content = (
            f"<h1>💼 {title}</h1>"
            f"<hr>"
            f"<p><b>Компания:</b> {company}{it_badge}</p>"
            f"<p>💰 <b>Зарплата:</b> {salary_str}</p>"
            f"<p>📍 <b>Город:</b> {area}</p>"
            f"<p><b>Опыт:</b> {experience}</p>"
            f"<blockquote>"
            f"<details>"
            f"<summary><b>Описание</b></summary>"
            f"<p>{description}</p>"
            f"</details>"
            f"</blockquote>"
            f"<p><b>Ключевые навыки:</b> {skills_text}</p>"
            f"<footer>Рейтинг соответствия: {rating_text}</footer>"
        )

        return {
            "id_vac": id_vac,
            "name": vac.get("name"),
            "url": vac.get("alternate_url"),
            "html_content": html_content,
        }

    @staticmethod
    async def search_vacancies(
        params: dict[str, Any],
        access_token: str,
        session: AsyncSession,
        http_session: aiohttp.ClientSession,
        tg_id: int,
    ) -> dict[str, Any]:
        url = f"{HHAPI.BASE_URL}/vacancies"
        current_params = params.copy()

        db_ids = await get_viewed_vacancy_ids(session, tg_id)
        viewed_vac_ids = set(str(vid) for vid in db_ids)

        headers = {
            "User-Agent": "StackMatchBot/1.0 (example@mail.ru)",
            "Authorization": f"Bearer {access_token}",
        }

        for attempt in range(5):
            flat_params = []
            for key, value in current_params.items():
                if isinstance(value, list):
                    for item in value:
                        flat_params.append((key, item))
                else:
                    flat_params.append((key, value))

            async with http_session.get(
                url, params=flat_params, headers=headers
            ) as response:
                if response.status != 200:
                    logger.error(
                        status = response.raise_for_status()
                    )

                data = await response.json()
                raw_vacan = data.get("items", [])

                if not raw_vacan:
                    return data

                # Фильтруем от просмотренного + СРАЗУ убираем дубликаты одинаковой удаленки!
                filtered_vacan = []
                seen_keys = set()

                for vac in raw_vacan:
                    vac_id = str(vac.get("id"))
                    if vac_id in viewed_vac_ids:
                        continue

                    # Ключ дедупликации: Имя вакансии + Имя компании
                    vac_key = f"{vac.get('name', '').lower()} | {vac.get('employer', {}).get('name', '').lower()}"
                    if vac_key not in seen_keys:
                        seen_keys.add(vac_key)
                        filtered_vacan.append(vac)

                if filtered_vacan:
                    data["items"] = filtered_vacan
                    return data

                current_params["page"] = current_params.get("page", 0) + 1

        data["items"] = []
        return data

    @staticmethod
    async def full_vacancy_id(
        vac_id: int, access_token, htpp_session: aiohttp.ClientSession
    ) -> dict:

        headers = {
            "User-Agent": "JobParserBot/1.0 (ваш_контактный_email@gmail.com)",
            "Authorization": f"Bearer {access_token}",
        }

        url = f"{HHAPI.BASE_URL}/vacancies/{vac_id}"

        async with htpp_session.get(url, headers=headers) as response:
            if response.status == 200:
                data = await response.json()

                return data

            else:
                error_text = await response.text()
                raise Exception(
                    f"Ошибка API hh.ru: {response.status}. Ответ: {error_text}"
                )

    @staticmethod
    async def get_key_skills(raw_skills: list) -> list:
        key_skills_list = []
        for item in raw_skills:
            skill_name = item.get("name")
            if skill_name:
                key_skills_list.append(skill_name)

        logger.info("Получены навыки вакансии", skills=key_skills_list)

        return key_skills_list

    @staticmethod
    async def test_connection():
        url = "https://api.hh.ru/vacancies"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": "https://hh.ru/",
        }
        async with (
            aiohttp.ClientSession(headers=headers, trust_env=False) as session,
            session.get(url, params={}) as response,
        ):
            print(await response.text())
