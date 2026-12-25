from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

MENU = "🏠 Меню"


def reply_keyboard(*rows: list[str]) -> ReplyKeyboardMarkup:
    """Собирает клавиатуру текущего раздела"""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text) for text in row] for row in rows],
        resize_keyboard=True,
        is_persistent=True,
    )


async def delete_message(bot, chat_id: int, message_id: int | None) -> None:
    """Удаляет сообщение, если Telegram это разрешает"""
    if message_id is not None:
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramBadRequest:
            pass


async def remember_screen(message: Message, sent: Message, state: FSMContext) -> None:
    """Запоминает новый экран и удаляет прошлый экран и сообщение с командой"""
    previous = (await state.get_data()).get("screen_id")
    await state.update_data(screen_id=sent.message_id)
    for message_id in {previous, message.message_id} - {None, sent.message_id}:
        await delete_message(message.bot, message.chat.id, message_id)
