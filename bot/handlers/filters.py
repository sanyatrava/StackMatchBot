"""
Панель фильтров (заменяет filters.py + весь filters_widget/* + filter_keyboard + filter_states).

Что изменилось по сравнению со старой версией:
  * Один экран = ОДНО сообщение. При переходе новый экран отправляется, а старый
    удаляется, чтобы чат оставался чистым.
  * Живой счётчик «найдено на hh.ru: N» обновляется при каждом клике.
  * Если вакансий 0 - бот сам предлагает, какой фильтр убрать и сколько станет вакансий.
  * Пресеты «в один тап» для типовых IT-ролей.
  * Автосохранение в БД на каждое действие. Кнопки «Готово/Сохранить» больше не нужны,
    а источник истины один - БД (никакого рассинхрона FSM-словаря и базы).
  * Кнопки текущего экрана хранятся в FSM и сопоставляются с действиями по тексту.
  * Ввод текста - через явное FSM-состояние, а не магическую строку `expecting`.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, replace

import aiohttp
import structlog
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
)
from bot.domain.search_filters import (
    CHOICES,
    LIST_FIELDS,
    PRESETS,
    FilterInputError,
    SearchFilters,
    format_int,
    parse_items,
    parse_salary,
    plural,
    relax_hints,
)
from bot.services.hh_count import make_counter
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import load_config
from bot.db.repos.repo_filters import get_user_filters, save_filters
from bot.db.repos.repo_user import save_user
from bot.services.city_mapper import CityMapper
from bot.services.navigation import MENU, delete_message, reply_keyboard

config = load_config()
logger = structlog.get_logger(__name__)
router = Router(name="Filters")


# ═════════════════════════ Описание экранов (презентация) ═════════════════════════


@dataclass(frozen=True)
class FieldView:
    key: str
    emoji: str
    title: str
    kind: str  # choice | list | text | salary | city


FIELDS = (
    FieldView("city", "🏙", "Город", "city"),
    FieldView("salary", "💰", "Зарплата", "salary"),
    FieldView("specialization", "🧭", "Направление", "text"),
    FieldView("user_tech_stack", "🛠", "Мой стек", "list"),
    FieldView("exp", "🕒", "Опыт", "choice"),
    FieldView("schedule", "📅", "График", "choice"),
    FieldView("workformat", "🏢", "Формат", "choice"),
    FieldView("find_key_words", "🔑", "Слова", "list"),
    FieldView("exclude_key_words", "🚫", "Исключить", "list"),
)
FIELD_BY_KEY = {f.key: f for f in FIELDS}

FILTER_GROUPS = (
    ("location", "Локация и зарплата", ("city", "salary")),
    ("profile", "Профессия и стек", ("specialization", "user_tech_stack")),
    ("work", "Опыт и формат", ("exp", "schedule", "workformat")),
    ("keywords", "Ключевые слова", ("find_key_words", "exclude_key_words")),
)
FILTER_GROUP_BY_KEY = {group[0]: group for group in FILTER_GROUPS}

PROMPTS = {
    "specialization": "<b>Направление</b>\nНапиши роль, которую ищешь. Например: <i>Python разработчик</i>",
    "salary": (
        "<b>Зарплата</b>\nНапиши сумму как удобно:\n"
        "• <code>150000</code> или <code>от 150к</code>\n"
        "• <code>до 300 000</code>\n"
        "• <code>100к - 200к</code>"
    ),
    "city": "<b>Город</b>\nНапиши название, можно сокращённо: <i>спб</i>, <i>москва</i>",
    "user_tech_stack": (
        "<b>Мой стек</b>\nПеречисли технологии через запятую:\n"
        "<i>Python, FastAPI, PostgreSQL, Docker</i>"
    ),
    "find_key_words": (
        "<b>Обязательные слова</b>\nЧерез запятую. Каждое должно встретиться в вакансии:\n"
        "<i>REST API, Django</i>"
    ),
    "exclude_key_words": (
        "<b>Исключить</b>\nЧерез запятую. Вакансии с этими словами не покажу:\n"
        "<i>PHP, 1С, стажировка</i>"
    ),
}

VACANCY_FORMS = ("вакансия", "вакансии", "вакансий")


@dataclass(frozen=True)
class FilterButton:
    text: str
    a: str
    f: str = ""
    i: int = -1


class FilterEdit(StatesGroup):
    browsing = State()
    waiting_text = State()


def _btn(text: str, a: str, f: str = "", i: int = -1) -> FilterButton:
    return FilterButton(text, a, f, i)


def _kb(rows: list[list[FilterButton]]) -> list[list[FilterButton]]:
    return rows


def _count_line(found: int | None) -> str:
    if found is None:
        return "🔎 <i>Число вакансий сейчас недоступно</i>"
    return f"🔎 Найдено на hh.ru: <b>{format_int(found)}</b> {plural(found, VACANCY_FORMS)}"


# ─────────── чистые функции построения экранов: данные -> (текст, клавиатура) ───────────


def build_dashboard(
    flt: SearchFilters,
    found: int | None,
    hints: list[tuple[str, int]],
    notice: str | None = None,
) -> tuple[str, list[list[FilterButton]]]:
    lines = ["⚙️ <b>Фильтры поиска</b>", "", _count_line(found), ""]

    described = flt.describe()
    if described:
        for key, value in described:
            fv = FIELD_BY_KEY[key]
            lines.append(f"{fv.emoji} <b>{fv.title}:</b> {html.escape(value)}")
        if flt.user_tech_stack:
            mode = "вкл" if flt.strict_stack_filter else "откл"
            lines.append(f"<b>Строгий стек:</b> {mode}")
    else:
        lines.append(
            "<i>Пока ничего не задано - покажу все вакансии. "
            "Выберите пресет или настройте поиск вручную</i>"
        )

    if flt.exclude_key_words and not (
        flt.specialization or flt.user_tech_stack or flt.find_key_words
    ):
        lines += ["", "<i>Исключения работают вместе с направлением, стеком или словами</i>"]

    if found == 0:
        lines += [
            "",
            "<b>Ничего не нашлось</b>" + (" Что, если ослабить:" if hints else ""),
        ]
    elif found is not None and found > 5000 and flt.active_count < 3:
        lines += ["", "<i>Слишком широкий поиск - добавьте стек или опыт</i>"]

    if notice:
        lines += ["", notice]

    rows: list[list[FilterButton]] = []
    for key, n in hints:
        rows.append(
            [
                _btn(
                    f"↩️ Убрать «{FIELD_BY_KEY[key].title}» → {format_int(n)}",
                    "rlx",
                    key,
                )
            ]
        )
    rows += [[_btn(title, "group", key)] for key, title, _ in FILTER_GROUPS]
    rows += [
        [_btn("Пресеты", "presets"), _btn("Сбросить всё", "rst")],
        [_btn("Искать вакансии" + (f" ({format_int(found)})" if found else ""), "go")],
        [_btn(MENU, "menu")],
    ]
    return "\n".join(lines), _kb(rows)


def build_group_view(
    group_key: str, flt: SearchFilters, found: int | None
) -> tuple[str, list[list[FilterButton]]]:
    """Собирает экран одной группы фильтров"""
    group = FILTER_GROUP_BY_KEY[group_key]
    lines = [f"<b>{group[1]}</b>", "", _count_line(found)]

    def field_button(key: str) -> FilterButton:
        field = FIELD_BY_KEY[key]
        mark = "✅" if flt.is_set(key) else "▫️"
        return _btn(f"{mark} {field.title}", "open", key)

    rows = [[field_button(key)] for key in group[2]]
    if group_key == "location":
        rows.append([_btn(f"Валюта: {flt.currency}", "cur")])
    if group_key == "profile":
        mode = "вкл" if flt.strict_stack_filter else "откл"
        rows.append([_btn(f"Строгий стек: {mode}", "strict")])
    rows.append([_btn("Назад", "home")])
    return "\n".join(lines), _kb(rows)


def build_choice_view(
    key: str, flt: SearchFilters, found: int | None
) -> tuple[str, list[list[FilterButton]]]:
    fv, spec = FIELD_BY_KEY[key], CHOICES[key]
    selected = set(getattr(flt, key))
    text = f"{fv.emoji} <b>{fv.title}</b>\nМожно выбрать несколько\n\n{_count_line(found)}"
    rows = [
        [_btn(("✅ " if opt.label in selected else "▫️ ") + opt.label, "tog", key, idx)]
        for idx, opt in enumerate(spec.options)
    ]
    rows.append([_btn("🧹 Сбросить", "clr", key), _btn("⬅️ Готово", "home")])
    return text, _kb(rows)


def build_list_view(key: str, flt: SearchFilters) -> tuple[str, list[list[FilterButton]]]:
    fv = FIELD_BY_KEY[key]
    items = getattr(flt, key)
    body = (
        ", ".join(f"<code>{html.escape(i)}</code>" for i in items)
        if items
        else "<i>пусто</i>"
    )
    hint = "\n\n<i>Нажмите на элемент, чтобы удалить его</i>" if items else ""
    text = f"{fv.emoji} <b>{fv.title}</b>\n{body}{hint}"

    rows: list[list[FilterButton]] = []
    chips = [_btn(f"❌ {item}", "del", key, idx) for idx, item in enumerate(items)]
    rows += [chips[i : i + 2] for i in range(0, len(chips), 2)]

    controls = [_btn("➕ Добавить", "add", key)]
    if key == "user_tech_stack":
        controls.append(_btn("⌨️ Подсказки", "suggest", key))
    rows.append(controls)
    rows.append([_btn("🧹 Очистить", "clr", key), _btn("⬅️ Назад", "home")])
    return text, _kb(rows)


def build_prompt_view(
    key: str, notice: str | None = None
) -> tuple[str, list[list[FilterButton]]]:
    kind = FIELD_BY_KEY[key].kind
    text = PROMPTS[key] + (f"\n\n{notice}" if notice else "")
    cancel = _btn("Назад", "open", key) if kind == "list" else _btn("Назад", "home")
    rows = [[cancel]] if kind == "list" else [[_btn("🧹 Очистить", "clr", key), cancel]]
    return text, _kb(rows)


def build_presets_view() -> tuple[str, list[list[FilterButton]]]:
    text = (
        "⚡ <b>Пресеты</b>\nОдно нажатие настроит направление, стек и опыт\n"
        "<i>Город и зарплата сохранятся</i>"
    )
    rows = [[_btn(p.title, "pre", i=idx)] for idx, p in enumerate(PRESETS)]
    rows.append([_btn("⬅️ Назад", "home")])
    return text, _kb(rows)


def build_city_picker(options: list[str]) -> tuple[str, list[list[FilterButton]]]:
    text = "<b>Выберите город</b>\n<i>Если нужного города нет, напишите название ещё раз</i>"
    rows = [[_btn(name, "cpick", i=idx)] for idx, name in enumerate(options)]
    rows.append([_btn("Назад", "home")])
    return text, _kb(rows)


# ═════════════════════════ Ввод/вывод ═════════════════════════


@dataclass
class Ctx:
    """Всё, что нужно, чтобы перерисовать панель: где она лежит и чем ходить в БД/hh"""

    bot: Bot
    chat_id: int
    message_id: int | None
    state: FSMContext
    session: AsyncSession
    tg_id: int
    http_session: aiohttp.ClientSession | None


async def _load(ctx: Ctx) -> SearchFilters:
    return SearchFilters.from_dict(await get_user_filters(ctx.session, ctx.tg_id))


async def _save(ctx: Ctx, flt: SearchFilters) -> None:
    await save_filters(ctx.session, flt.to_dict(), ctx.tg_id)


def _make_counter(ctx: Ctx):
    if ctx.http_session is None:
        return None
    return make_counter(
        ctx.http_session, config.access_token.access_token, CityMapper.get_city_id
    )


async def _render(ctx: Ctx, text: str, kb: list[list[FilterButton]]) -> None:
    """Отправляет экран с Reply-кнопками и запоминает доступные действия"""
    old_message_id = ctx.message_id
    if not any(button.text == MENU for row in kb for button in row):
        kb = [*kb, [_btn(MENU, "menu")]]
    # Делаем подписи уникальными при совпадении названий.
    actions = {}
    labels = []
    for row in kb:
        label_row = []
        for button in row:
            label = button.text
            while label in actions:
                label += "·"
            label_row.append(label)
            actions[label] = {"a": button.a, "f": button.f, "i": button.i}
        labels.append(label_row)
    sent = await ctx.bot.send_message(
        chat_id=ctx.chat_id, text=text, reply_markup=reply_keyboard(*labels),
        parse_mode="HTML",
    )
    ctx.message_id = sent.message_id
    await ctx.state.update_data(panel_id=sent.message_id, screen_id=sent.message_id, filter_actions=actions)
    if await ctx.state.get_state() != FilterEdit.waiting_text.state:
        await ctx.state.set_state(FilterEdit.browsing)
    await delete_message(ctx.bot, ctx.chat_id, old_message_id)


async def _try_delete(message: Message) -> None:
    await delete_message(message.bot, message.chat.id, message.message_id)


# ─────────── экраны ───────────


async def dashboard(
    ctx: Ctx, flt: SearchFilters | None = None, notice: str | None = None
) -> None:
    flt = flt or await _load(ctx)
    counter = _make_counter(ctx)
    found = await counter(flt) if counter else None
    hints: list[tuple[str, int]] = []
    if counter and found == 0 and flt.active_count:
        hints = await relax_hints(flt, counter)
    text, kb = build_dashboard(flt, found, hints, notice)
    await _render(ctx, text, kb)


async def choice_view(ctx: Ctx, key: str, flt: SearchFilters | None = None) -> None:
    flt = flt or await _load(ctx)
    counter = _make_counter(ctx)
    found = await counter(flt) if counter else None
    text, kb = build_choice_view(key, flt, found)
    await _render(ctx, text, kb)


async def list_view(ctx: Ctx, key: str, flt: SearchFilters | None = None) -> None:
    flt = flt or await _load(ctx)
    text, kb = build_list_view(key, flt)
    await _render(ctx, text, kb)


async def prompt_view(ctx: Ctx, key: str, notice: str | None = None) -> None:
    await ctx.state.set_state(FilterEdit.waiting_text)
    await ctx.state.update_data(field=key, panel_id=ctx.message_id)
    text, kb = build_prompt_view(key, notice)
    await _render(ctx, text, kb)


async def _show_for(ctx: Ctx, key: str, flt: SearchFilters) -> None:
    """После изменения поля показываем тот экран, с которого пришли"""
    kind = FIELD_BY_KEY[key].kind
    if kind == "choice":
        await choice_view(ctx, key, flt)
    elif kind == "list":
        await list_view(ctx, key, flt)
    else:
        await dashboard(ctx, flt)


def _find_cities(query: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in CityMapper.search_cities(query, limit=8):
        name = (name or "").strip()
        if name and name != "." and name not in seen:
            seen.add(name)
            out.append(name)
    return out


# ═════════════════════════ Обработчики ═════════════════════════


@router.message(Command("show_filters"))
async def show_filters(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    tg_id: int | None = None,
    http_session: aiohttp.ClientSession | None = None,
):
    """Точка входа. Сигнатура совместима со старой (главное меню вызывает её с tg_id)"""
    if tg_id is None:
        tg_id = message.from_user.id
        await save_user(session, tg_id, message.from_user.username)
    else:
        await save_user(session, tg_id)

    previous = (await state.get_data()).get("screen_id")
    await state.clear()
    ctx = Ctx(
        message.bot, message.chat.id, previous or message.message_id,
        state, session, tg_id, http_session,
    )
    await dashboard(ctx)
    if message.message_id != previous:
        await _try_delete(message)


async def _run_filter_action(ctx: Ctx, action: dict, message: Message) -> None:
    """Выполняет действие только из клавиатуры текущего экрана"""
    a, key, index = action["a"], action["f"], action["i"]
    flt = await _load(ctx)
    await ctx.state.set_state(FilterEdit.browsing)
    if a == "home":
        await dashboard(ctx, flt)
    elif a == "group":
        counter = _make_counter(ctx)
        found = await counter(flt) if counter else None
        await _render(ctx, *build_group_view(key, flt, found))
    elif a == "open":
        await _show_for_open(ctx, key, flt)
    elif a == "add":
        await prompt_view(ctx, key)
    elif a == "suggest":
        from bot.handlers.inline_keyboard import TECH_DICTIONARY

        options = [tech for tech in TECH_DICTIONARY if tech not in flt.user_tech_stack][:8]
        rows = [[_btn(tech, "tech", key, i) for i, tech in enumerate(options[j:j+2], j)]
                for j in range(0, len(options), 2)]
        rows.append([_btn("➕ Добавить вручную", "add", key), _btn("Назад", "open", key)])
        await ctx.state.update_data(tech_options=options)
        await _render(ctx, "🛠 <b>Популярные технологии</b>", rows)
    elif a == "tech":
        options = (await ctx.state.get_data()).get("tech_options", [])
        if 0 <= index < len(options):
            flt = flt.add_items(key, [options[index]])
            await _save(ctx, flt)
        await list_view(ctx, key, flt)
    elif a == "tog":
        flt = flt.toggle(key, CHOICES[key].options[index].label)
        await _save(ctx, flt)
        await choice_view(ctx, key, flt)
    elif a == "del":
        flt = flt.remove_at(key, index)
        await _save(ctx, flt)
        await list_view(ctx, key, flt)
    elif a in {"clr", "rlx"}:
        flt = flt.without(key)
        await _save(ctx, flt)
        if a == "clr":
            await _show_for(ctx, key, flt)
        else:
            await dashboard(ctx, flt)
    elif a == "cur":
        flt = flt.next_currency()
        await _save(ctx, flt)
        await dashboard(ctx, flt)
    elif a == "strict":
        flt = replace(flt, strict_stack_filter=not flt.strict_stack_filter)
        await _save(ctx, flt)
        await dashboard(ctx, flt)
    elif a == "presets":
        await _render(ctx, *build_presets_view())
    elif a == "pre":
        flt = PRESETS[index].apply(flt)
        await _save(ctx, flt)
        await dashboard(ctx, flt)
    elif a == "rst":
        flt = SearchFilters()
        await _save(ctx, flt)
        await dashboard(ctx, flt)
    elif a == "cpick":
        options = (await ctx.state.get_data()).get("city_options", [])
        if 0 <= index < len(options):
            flt = replace(flt, city=options[index])
            await _save(ctx, flt)
        await dashboard(ctx, flt)
    elif a == "go":
        from bot.handlers.find_vacancies import finder

        await finder(message, ctx.session, ctx.http_session, ctx.state, ctx.tg_id)
    elif a == "menu":
        from bot.services.main_menu import send_main_menu

        await send_main_menu(message, ctx.session, ctx.state)


async def _show_for_open(ctx: Ctx, key: str, flt: SearchFilters) -> None:
    """Открывает экран выбранного поля"""
    if FIELD_BY_KEY[key].kind in {"choice", "list"}:
        await _show_for(ctx, key, flt)
    else:
        await prompt_view(ctx, key)


# ─────────── ввод текста ───────────


@router.message(FilterEdit.browsing, F.text.startswith("добавить_стек:"))
@router.message(FilterEdit.waiting_text, F.text.startswith("добавить_стек:"))
async def on_inline_stack_pick(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    http_session: aiohttp.ClientSession | None = None,
):
    """Пользователь выбрал технологию в inline-подсказках («stack: ...») - прилетает такое сообщение"""
    tech = message.text.split(":", 1)[1].strip()
    await _try_delete(message)
    if not tech:
        return

    panel_id = (await state.get_data()).get("panel_id")
    if panel_id is None:
        sent = await message.answer("Загружаю")
        panel_id = sent.message_id
        await state.update_data(panel_id=panel_id)
    ctx = Ctx(
        message.bot,
        message.chat.id,
        panel_id,
        state,
        session,
        message.from_user.id,
        http_session,
    )

    flt = (await _load(ctx)).add_items("user_tech_stack", [tech])
    await _save(ctx, flt)
    await state.set_state(FilterEdit.browsing)
    await list_view(ctx, "user_tech_stack", flt)


@router.message(FilterEdit.browsing, F.text, ~F.text.startswith("/"))
@router.message(FilterEdit.waiting_text, F.text, ~F.text.startswith("/"))
async def on_text(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    http_session: aiohttp.ClientSession | None = None,
):
    data = await state.get_data()
    key = data.get("field")
    panel_id = data.get("panel_id")
    action = data.get("filter_actions", {}).get(message.text)
    if action:
        ctx = Ctx(message.bot, message.chat.id, panel_id, state, session, message.from_user.id, http_session)
        await _run_filter_action(ctx, action, message)
        await _try_delete(message)
        return
    if await state.get_state() != FilterEdit.waiting_text.state:
        return
    if key not in FIELD_BY_KEY:
        await state.set_state(None)
        return

    if panel_id is None:
        sent = await message.answer("Загружаю")
        panel_id = sent.message_id
        await state.update_data(panel_id=panel_id)
    ctx = Ctx(
        message.bot,
        message.chat.id,
        panel_id,
        state,
        session,
        message.from_user.id,
        http_session,
    )

    text = (message.text or "").strip()
    flt = await _load(ctx)
    try:
        if key == "city":
            options = _find_cities(text)
            if not options:
                raise FilterInputError(
                    "Не нашёл такой город. Попробуйте полное название"
                )
            await state.update_data(city_options=options)
            await _try_delete(message)
            picker_text, picker_kb = build_city_picker(options)
            await _render(ctx, picker_text, picker_kb)
            return
        if key == "salary":
            low, high = parse_salary(text)
            flt = replace(flt, salary_from=low, salary_to=high)
        elif key == "specialization":
            flt = replace(flt, specialization=text[:100])
        elif key in LIST_FIELDS:
            items = parse_items(text)
            if not items:
                raise FilterInputError(
                    "Не разобрал ни одного слова. Напишите через запятую"
                )
            flt = flt.add_items(key, items)
    except FilterInputError as exc:
        await _try_delete(message)
        await prompt_view(ctx, key, notice=f"Ошибка: {html.escape(str(exc))}")
        return

    await _save(ctx, flt)
    await state.set_state(None)
    await _try_delete(message)
    await _show_for(ctx, key, flt)
