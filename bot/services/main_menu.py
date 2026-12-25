# bot/services/menu_logic.py
from html import escape

from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichMessage,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession


async def send_main_menu(
    event: Message | CallbackQuery, session: AsyncSession, edit: bool = False
):
    """
    Генерирует и отправляет Главное меню.
    event может быть как Message (от команды /start), так и CallbackQuery (от кнопок).
    """
    # ГАРАНТИРОВАННО ПОЛУЧАЕМ ИМЯ РЕАЛЬНОГО ЮЗЕРА, А НЕ БОТА
    if isinstance(event, CallbackQuery):
        user_first_name = event.from_user.first_name
        target_message = event.message  # Сообщение, которое будем редактировать
    else:
        user_first_name = event.from_user.first_name
        target_message = event  # Сообщение, на которое будем отвечать

    # Формируем HTML, используя строго отфильтрованное имя человека
    html_content = (
        "<h1>🤖 StackMatch</h1>"
        "<hr>"
        f"<p>Привет, <b>{escape(user_first_name or 'друг')}</b>!</p>"
        "<p>Подберу вакансии, запомню твои лайки и со временем сделаю ленту точнее.</p>"
        "<blockquote>Начни с поиска или выбери быстрый IT-пресет. Все изменения фильтров сохраняются автоматически.</blockquote>"
        "<p>💼 поиск · ⚡ быстрый старт · ⭐ избранное</p>"
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💼 Найти вакансии", callback_data="start_search_vacancies")],
            [InlineKeyboardButton(text="⚡ Быстрый старт IT", callback_data="menu_quick_it")],
            [
                InlineKeyboardButton(
                    text="⚙️ Настройка фильтров", callback_data="menu_open_filters"
                ),
                InlineKeyboardButton(text="⭐️ Избранное", callback_data="menu_open_history"),
            ],
            [InlineKeyboardButton(text="❓ Помощь", callback_data="menu_open_help")],
        ]
    )

    rich_message = InputRichMessage(html=html_content)

    if edit:
        # Редактируем сообщение бота, но имя внутри будет человеческое!
        await target_message.edit_text(rich_message=rich_message, reply_markup=keyboard)
    else:
        await target_message.answer_rich(
            rich_message=rich_message, reply_markup=keyboard
        )
