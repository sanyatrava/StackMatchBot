import aiohttp
import structlog
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.repos.repo_user import save_user
from bot.handlers.filters import show_filters
from bot.handlers.find_vacancies import finder
from bot.handlers.vac_history import show_all_history_messages
from bot.services.main_menu import send_main_menu
from bot.services.navigation import MENU, remember_screen, reply_keyboard
from bot.services.send_daily_vac import check_vacancies

logger = structlog.get_logger(__name__)
router = Router(name="start")


@router.message(CommandStart())
@router.message(F.text.in_({MENU, "Меню", "В меню"}))
async def start(message: Message, session: AsyncSession, state: FSMContext) -> None:
    """Открывает главное меню из любого раздела"""
    await save_user(
        session=session,
        tg_id=message.from_user.id,
        username=message.from_user.username,
        name=message.from_user.first_name,
    )
    await send_main_menu(message, session, state)


@router.message(Command("test"))
async def for_tests(message: Message, http_session: aiohttp.ClientSession):
    """Запускает ручную проверку ежедневной рассылки"""
    await check_vacancies(bot=message.bot, http_session=http_session)


@router.callback_query(F.data == "start_search_vacancies")
async def callback_start_search(
    callback: CallbackQuery, session: AsyncSession, state: FSMContext,
    http_session: aiohttp.ClientSession,
):
    await callback.answer()
    await finder(callback.message, session, http_session, state, callback.from_user.id)


@router.callback_query(F.data == "menu_open_history")
async def callback_open_history(
    callback: CallbackQuery, session: AsyncSession, state: FSMContext,
    http_session: aiohttp.ClientSession,
):
    await callback.answer()
    await show_all_history_messages(
        callback.message, session, state, callback.from_user.id, http_session
    )


@router.callback_query(F.data == "menu_open_filters")
async def callback_open_filters(
    callback: CallbackQuery, session: AsyncSession, state: FSMContext,
    http_session: aiohttp.ClientSession,
):
    await callback.answer()
    await show_filters(callback.message, state, session, callback.from_user.id, http_session)


async def _show_help(message: Message, state: FSMContext) -> None:
    """Показывает временную заглушку раздела помощи"""
    sent = await message.answer(
        "❔ <b>Раздел помощи</b>\n\n",
        parse_mode="HTML",
        reply_markup=reply_keyboard([MENU]),
    )
    await remember_screen(message, sent, state)
    await state.clear()
    await state.update_data(screen_id=sent.message_id)


@router.callback_query(F.data == "menu_open_help")
async def callback_open_help(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await _show_help(callback.message, state)


@router.message(Command("help"))
async def help(message: Message, state: FSMContext) -> None:
    await _show_help(message, state)
