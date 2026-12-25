from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove

from bot.domain.search_filters import SearchFilters
from bot.handlers import filters, find_vacancies, vac_history
from bot.services.main_menu import get_main_keyboard, send_main_menu
from bot.services.navigation import MENU


def make_state():
    return FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))


def make_message():
    bot = SimpleNamespace(delete_message=AsyncMock(), send_message=AsyncMock(
        return_value=SimpleNamespace(message_id=300)
    ))
    return SimpleNamespace(
        bot=bot, chat=SimpleNamespace(id=2), message_id=100,
        from_user=SimpleNamespace(id=2, first_name="Александр"),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=200)),
        answer_rich=AsyncMock(return_value=SimpleNamespace(message_id=300)),
    )


def test_main_and_search_keyboards():
    """Проверяет разделение кнопок меню и действий в ленте"""
    main = get_main_keyboard()
    assert isinstance(main, InlineKeyboardMarkup)
    assert len([b for row in main.inline_keyboard for b in row]) == 4
    search = find_vacancies.get_vacancy_keyboard()
    assert isinstance(search, ReplyKeyboardMarkup)
    assert [b.text for row in search.keyboard for b in row] == [
        find_vacancies.LIKE, find_vacancies.SKIP,
        find_vacancies.PREV, find_vacancies.NEXT, MENU,
    ]


@pytest.mark.asyncio
async def test_return_to_menu():
    """При возврате удаляются старый экран, команда и временное сообщение"""
    state = make_state()
    await state.update_data(screen_id=99)
    message = make_message()
    await send_main_menu(message, None, state)
    assert isinstance(message.answer.call_args.kwargs["reply_markup"], ReplyKeyboardRemove)
    assert isinstance(message.answer_rich.call_args.kwargs["reply_markup"], InlineKeyboardMarkup)
    assert {call.args[1] for call in message.bot.delete_message.await_args_list} == {99, 100, 200}
    assert (await state.get_data()) == {"screen_id": 300}


@pytest.mark.asyncio
async def test_filter_reply_screen():
    """Сохраняет соответствие Reply-кнопок и действий в текущем экране"""
    state = make_state()
    message = make_message()
    ctx = filters.Ctx(message.bot, 2, 99, state, None, 2, None)
    text, buttons = filters.build_group_view("profile", SearchFilters(), None)
    await filters._render(ctx, text, buttons)
    markup = message.bot.send_message.call_args.kwargs["reply_markup"]
    assert isinstance(markup, ReplyKeyboardMarkup)
    actions = (await state.get_data())["filter_actions"]
    assert set(actions) == {b.text for row in markup.keyboard for b in row}
    assert actions[MENU]["a"] == "menu"
    assert any(v["f"] == "user_tech_stack" and v["a"] == "open" for v in actions.values())
    assert await state.get_state() == filters.FilterEdit.browsing.state


@pytest.mark.asyncio
async def test_filter_reply_toggle(monkeypatch):
    """Нажатие на кнопку выбора сохраняет фильтр и обновляет экран"""
    state = make_state()
    message = make_message()
    ctx = filters.Ctx(message.bot, 2, 99, state, None, 2, None)
    monkeypatch.setattr(filters, "_load", AsyncMock(return_value=SearchFilters()))
    save = AsyncMock()
    monkeypatch.setattr(filters, "_save", save)
    await filters.choice_view(ctx, "exp")
    action_text = next(k for k, v in (await state.get_data())["filter_actions"].items() if v["a"] == "tog")
    message.text = action_text
    await filters.on_text(message, state, None)
    assert save.call_args.args[1].exp == ("Без опыта",)
    assert isinstance(message.bot.send_message.call_args.kwargs["reply_markup"], ReplyKeyboardMarkup)


@pytest.mark.asyncio
async def test_browse_back_recalculates(monkeypatch):
    """Пересчитывает рейтинг предыдущей вакансии и удаляет старую карточку"""
    state = make_state()
    message = make_message()
    message.text = find_vacancies.PREV
    await state.update_data(screen_id=99, vacancies=[{"id": "1"}, {"id": "2"}], current_index=1)
    monkeypatch.setattr(find_vacancies, "get_user_filters", AsyncMock(return_value={}))
    monkeypatch.setattr(find_vacancies, "get_user", AsyncMock(return_value=SimpleNamespace(skills=[], liked=[], disliked=[])))
    score = AsyncMock(return_value=12)
    monkeypatch.setattr(find_vacancies.HHAPI, "personalize_score_safe", score)
    monkeypatch.setattr(find_vacancies.HHAPI, "format_vacancies", AsyncMock(return_value={"html_content": "<h1>Вакансия</h1>", "url": "https://hh.ru/1"}))
    await find_vacancies.process_vacancy_action(message, state, None, None)
    score.assert_awaited_once()
    assert (await state.get_data())["current_index"] == 0
    assert (await state.get_data())["vacancies"][0]["calculated_score"] == 12
    assert {c.args[1] for c in message.bot.delete_message.await_args_list} == {99, 100}


@pytest.mark.asyncio
async def test_favorite_keyboard():
    """Избранное показывает одну карточку с Reply-навигацией"""
    state = make_state()
    message = make_message()
    favorites = [
        SimpleNamespace(vacancy_id=str(i), vacancy_title=f"Вакансия {i}", vacancy_url="https://hh.ru/1",
                        vacancy_data={}, created_at=datetime(2026, 12, 25))
        for i in range(2)
    ]
    await vac_history._show_favorite(message, state, favorites, 0, None)
    markup = message.answer_rich.call_args.kwargs["reply_markup"]
    assert isinstance(markup, ReplyKeyboardMarkup)
    assert [b.text for row in markup.keyboard for b in row] == [
        vac_history.NEXT, vac_history.REMOVE, MENU,
    ]
    assert (await state.get_data())["favorite_id"] == "0"
