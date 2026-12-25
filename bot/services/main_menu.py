from html import escape

from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichMessage,
    Message,
    ReplyKeyboardRemove,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.services.navigation import delete_message, remember_screen


def get_main_keyboard() -> InlineKeyboardMarkup:
    """Создаёт кнопки, привязанные к сообщению главного меню"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔎 Найти вакансии", callback_data="start_search_vacancies")],
        [
            InlineKeyboardButton(text="⚙️ Фильтры", callback_data="menu_open_filters"),
            InlineKeyboardButton(text="⭐ Избранное", callback_data="menu_open_history"),
        ],
        [InlineKeyboardButton(text="❔ Помощь", callback_data="menu_open_help")],
    ])


def build_main_menu_html(first_name: str | None) -> str:
    """Собирает короткий текст главного экрана"""
    name = escape(first_name or "друг")
    return (
        f"<p>Привет, <b>{name}</b> 👋</p>"
        "<p>Ищи вакансии, сохраняй понравившиеся и настраивай выдачу под себя</p>"
        "<blockquote>Фильтры сохраняются автоматически, а лента учится на твоих лайках</blockquote>"
    )


async def send_main_menu(
    event: Message | CallbackQuery, session: AsyncSession, state: FSMContext
):
    """Отправляет главное меню и скрывает клавиатуру предыдущего раздела"""
    target = event.message if isinstance(event, CallbackQuery) else event
    name = event.from_user.first_name
    # В одном сообщении нельзя одновременно показать Inline и удалить Reply-клавиатуру.
    reset = await target.answer("🏠 Меню", reply_markup=ReplyKeyboardRemove())
    sent = await target.answer_rich(
        rich_message=InputRichMessage(html=build_main_menu_html(name)),
        reply_markup=get_main_keyboard(),
    )
    await remember_screen(target, sent, state)
    await delete_message(target.bot, target.chat.id, reset.message_id)
    await state.clear()
    await state.update_data(screen_id=sent.message_id)
    return sent
