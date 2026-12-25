from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove

from bot.domain.search_filters import SearchFilters
from bot.domain.vacancy_rating import Rating, RatingProfile, Reaction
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
    monkeypatch.setattr(find_vacancies, "load_rating_profile", AsyncMock(return_value=RatingProfile(SearchFilters())))
    def calculate(vacancy, profile):
        vacancy["calculated_score"] = 12
        return Rating(12)
    score = Mock(side_effect=calculate)
    monkeypatch.setattr(find_vacancies, "calculate_rating", score)
    monkeypatch.setattr(find_vacancies.HHAPI, "format_vacancies", AsyncMock(return_value={"html_content": "<h1>Вакансия</h1>", "url": "https://hh.ru/1"}))
    await find_vacancies.process_vacancy_action(message, state, None, None)
    score.assert_called_once()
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


@pytest.mark.asyncio
async def test_score_uses_full_details_on_first_next_and_back(monkeypatch):
    """Рейтинг на карточке использует те же навыки, что видит пользователь"""
    state = make_state()
    message = make_message()
    http_session = object()
    monkeypatch.setattr(find_vacancies, "save_user", AsyncMock())
    profile = RatingProfile(SearchFilters(user_tech_stack=("Python", "Docker")))
    profile_loader = AsyncMock(return_value=profile)
    monkeypatch.setattr(find_vacancies, "load_rating_profile", profile_loader)
    monkeypatch.setattr(find_vacancies, "filters_to_params_hh_api", AsyncMock(return_value={}))
    monkeypatch.setattr(find_vacancies.HHAPI, "search_vacancies", AsyncMock(return_value={
        "items": [{"id": "1", "name": "Разработчик"}, {"id": "2", "name": "Инженер"}]
    }))
    details = AsyncMock(side_effect=[
        {"key_skills": [{"name": "Python"}], "description": "Backend"},
        {"key_skills": [{"name": "Python"}, {"name": "Docker"}], "description": "Инфраструктура"},
    ])
    monkeypatch.setattr(find_vacancies.HHAPI, "full_vacancy_id", details)

    await find_vacancies.finder(message, None, http_session, state)
    assert "Рейтинг соответствия: 50%" in message.answer_rich.call_args.kwargs["rich_message"].html
    message.text = find_vacancies.NEXT
    await find_vacancies.process_vacancy_action(message, state, None, http_session)
    assert "Рейтинг соответствия: 100%" in message.answer_rich.call_args.kwargs["rich_message"].html

    # Профиль изменился после первого показа, а данные вакансии уже загружены.
    profile_loader.return_value = RatingProfile(profile.filters, (
        Reaction("3", "like", frozenset({"python"}), datetime.now(UTC)),
    ))
    message.text = find_vacancies.PREV
    await find_vacancies.process_vacancy_action(message, state, None, http_session)
    assert "Рейтинг соответствия: 56%" in message.answer_rich.call_args.kwargs["rich_message"].html
    assert details.await_count == 2


@pytest.mark.asyncio
async def test_strict_filter_checks_full_details(monkeypatch):
    """Краткая выдача не должна исключать вакансии до проверки полного стека"""
    state = make_state()
    message = make_message()
    monkeypatch.setattr(find_vacancies, "save_user", AsyncMock())
    monkeypatch.setattr(find_vacancies, "load_rating_profile", AsyncMock(return_value=RatingProfile(
        SearchFilters(user_tech_stack=("Python", "Docker"), strict_stack_filter=True)
    )))
    monkeypatch.setattr(find_vacancies, "filters_to_params_hh_api", AsyncMock(return_value={}))
    monkeypatch.setattr(find_vacancies.HHAPI, "search_vacancies", AsyncMock(return_value={
        "items": [{"id": "1", "name": "Стажёр"}, {"id": "2", "name": "Разработчик"}]
    }))
    monkeypatch.setattr(find_vacancies.HHAPI, "full_vacancy_id", AsyncMock(side_effect=[
        {"key_skills": [{"name": "Excel"}]},
        {"key_skills": [{"name": "Python"}, {"name": "Docker"}]},
    ]))
    await find_vacancies.finder(message, None, object(), state)
    assert "Рейтинг соответствия: 100%" in message.answer_rich.call_args.kwargs["rich_message"].html
    assert [vac["id"] for vac in (await state.get_data())["vacancies"]] == ["2"]


@pytest.mark.asyncio
async def test_real_history_reranks_unseen_and_next_is_neutral(monkeypatch, db_session):
    """Проверяет обучение через настоящую БД и сохранение порядка просмотра."""
    from bot.db.repos.repo_vacancies import get_rating_reactions

    state = make_state()
    message = make_message()
    http_session = object()
    monkeypatch.setattr(find_vacancies, "filters_to_params_hh_api", AsyncMock(return_value={}))
    monkeypatch.setattr(find_vacancies.HHAPI, "search_vacancies", AsyncMock(return_value={
        "items": [
            {"id": "1", "name": "Python Backend"},
            {"id": "2", "name": "Docker инженер"},
            {"id": "3", "name": "Python разработчик"},
        ]
    }))

    async def details(vacancy_id, token, session):
        skill = "Docker" if vacancy_id == "2" else "Python"
        return {"key_skills": [{"name": skill}]}

    loader = AsyncMock(side_effect=details)
    monkeypatch.setattr(find_vacancies.HHAPI, "full_vacancy_id", loader)
    await find_vacancies.finder(message, db_session, http_session, state)
    assert "Рейтинг соответствия: недостаточно данных" in message.answer_rich.call_args.kwargs["rich_message"].html
    message.text = find_vacancies.LIKE
    await find_vacancies.process_vacancy_action(message, state, db_session, http_session)
    assert "Рейтинг соответствия: 75%" in message.answer_rich.call_args.kwargs["rich_message"].html
    data = await state.get_data()
    assert [vac["id"] for vac in data["vacancies"]] == ["1", "3", "2"]

    message.text = find_vacancies.NEXT
    await find_vacancies.process_vacancy_action(message, state, db_session, http_session)
    assert "Рейтинг соответствия: 50%" in message.answer_rich.call_args.kwargs["rich_message"].html
    message.text = find_vacancies.PREV
    await find_vacancies.process_vacancy_action(message, state, db_session, http_session)
    assert "Рейтинг соответствия: 75%" in message.answer_rich.call_args.kwargs["rich_message"].html
    history = await get_rating_reactions(db_session, 2)
    assert len(history) == 1 and history[0].action == "like"
    assert loader.await_count == 3
