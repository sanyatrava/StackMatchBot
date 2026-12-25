import traceback

import aiohttp
import structlog
from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from bot.config import load_config
from bot.db.database import Async_Fabric_Session
from bot.db.repos.repo_user import get_all_user_ids
from bot.db.repos.rpeo_notifications import add_top5_vaca_in_notification
from bot.services.to_hhApi import HHAPI, filters_to_params_hh_api
from bot.services.vacancy_ranking import load_rating_profile, select_daily_vacancies

logger = structlog.get_logger(__name__)


config = load_config()


async def check_vacancies(bot: Bot, http_session: aiohttp.ClientSession) -> list:
    """
    проверяет из новых вакансий самые лучшие топ-5 и отправляет пользователю
    каждые 24 часа
    """

    async with Async_Fabric_Session() as bot_session:
        users_ids = await get_all_user_ids(bot_session)


        for tg_id in users_ids:
            try:
                profile = await load_rating_profile(bot_session, tg_id)

                if not profile.filters.active_count and not any(reaction.skills for reaction in profile.reactions):
                    continue

                params = await filters_to_params_hh_api(tg_id, bot_session)

                raw_data = await HHAPI.search_vacancies(
                    params,
                    config.access_token.access_token,
                    session=bot_session,
                    http_session=http_session,
                    tg_id=tg_id,
                )

                vacs = raw_data.get("items", [])

                if not vacs:
                    continue

                top5_vac = await select_daily_vacancies(vacs, profile, http_session)

                # отправка уведомления пользователю
                if top5_vac:
                    notification_text = (
                        "📌 <b>Ежедневный подбор</b>\n\n"
                        "<blockquote>"
                        "Я проанализировал свежие обновления на HeadHunter "
                        f"и нашёл <b>{len(top5_vac)}</b> подходящих вакансий"
                        "</blockquote>"
                    )

                    # Красивая инлайн-кнопка
                    inline_keyboard = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="🔎 Показать ТОП-5 подходящих",
                                    callback_data="show_daily_top",
                                )
                            ]
                        ]
                    )

                    # Отправка пользователю
                    await bot.send_message(
                        chat_id=tg_id,
                        text=notification_text,
                        parse_mode="HTML",
                        reply_markup=inline_keyboard,
                    )

                for vac in top5_vac:
                    try:
                        await add_top5_vaca_in_notification(bot_session, tg_id, vac)
                    except Exception:
                        await bot_session.rollback()
                        logger.info("!! ОШИБКА !!" + "не удалось добавить уведомления")

            except Exception:
                logger.info("!! ОШИБКА !!", tg_id=tg_id, Command="/test")

                traceback.print_exc()
