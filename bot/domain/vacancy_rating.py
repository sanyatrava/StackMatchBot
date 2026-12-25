"""Расчёт рейтинга вакансий без зависимости от Telegram, HTTP и базы данных"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime

from bot.domain.search_filters import EXPERIENCE, SCHEDULE, SearchFilters


STACK_WEIGHT = 50
ROLE_WEIGHT = 20
CONDITIONS_WEIGHT = 15
HISTORY_WEIGHT = 15
SKIP_WEIGHT = 0.25
HALF_LIFE_DAYS = 45
TEXT_MATCH_WEIGHT = 0.75

ALIASES = {
    "postgresql": ("postgres", "postgresql"),
    "javascript": ("javascript", "js"),
    "typescript": ("typescript", "ts"),
    "go": ("go", "golang"),
    "node.js": ("node.js", "nodejs", "node js"),
    "c#": ("c#", "c sharp", "csharp"),
    "c++": ("c++", "cpp"),
    "kubernetes": ("kubernetes", "k8s"),
}
CANONICAL = {alias: key for key, aliases in ALIASES.items() for alias in aliases}
WORK_FORMATS = {
    "Удалённо": {"remote"},
    "На месте работодателя": {"office", "on_site", "onsite"},
    "Гибрид": {"hybrid"},
    "Разъездной": {"mobile", "field_work"},
}


def normalize(text: str) -> str:
    """Приводит текст к единому регистру и формату"""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").split())


def normalize_skill(name: str) -> str:
    name = normalize(name)
    return CANONICAL.get(name, name)


def _contains(text: str, term: str) -> bool:
    # Границы учитывают C#, C++ и буквенно-цифровые технологии
    return bool(term and re.search(r"(?<![\w+#.])" + re.escape(term) + r"(?![\w+#])", text))


def _text(value: object) -> str:
    return normalize(html.unescape(re.sub(r"<[^>]*>", " ", str(value or ""))))


def vacancy_skills(vacancy: dict) -> frozenset[str]:
    """Читает и дедуплицирует теги HH, в том числе старые строковые записи"""
    names = (item.get("name") if isinstance(item, dict) else item
             for item in vacancy.get("key_skills") or [])
    return frozenset(normalize_skill(name) for name in names if isinstance(name, str) and name.strip())


@dataclass(frozen=True)
class VacancyFeatures:
    title: str
    text: str
    skills: frozenset[str]

    @classmethod
    def from_vacancy(cls, vacancy: dict) -> VacancyFeatures:
        title = _text(vacancy.get("name"))
        snippet = vacancy.get("snippet") or {}
        description = vacancy.get("description") or " ".join(
            str(snippet.get(key) or "") for key in ("requirement", "responsibility")
        )
        skills = vacancy_skills(vacancy)
        return cls(title, " ".join((title, _text(description), *sorted(skills))), skills)

    def match(self, skill: str) -> float:
        if skill in self.skills:
            return 1.0
        if any(_contains(self.text, alias) for alias in ALIASES.get(skill, (skill,))):
            return TEXT_MATCH_WEIGHT
        return 0.0


@dataclass(frozen=True)
class Reaction:
    vacancy_id: str
    action: str
    skills: frozenset[str]
    created_at: datetime


@dataclass(frozen=True)
class RatingProfile:
    filters: SearchFilters
    reactions: tuple[Reaction, ...] = ()


@dataclass(frozen=True)
class Rating:
    percent: int | None
    eligible: bool = True


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _ids(value: object) -> set[str]:
    items = value if isinstance(value, list) else [value]
    return {
        normalize(str(item.get("id") if isinstance(item, dict) else item))
        for item in items if item and (not isinstance(item, dict) or item.get("id"))
    }


def _choice_score(selected: tuple[str, ...], spec, actual: set[str]) -> float | None:
    wanted = {normalize(opt.hh_value) for opt in spec.options if opt.label in selected and opt.hh_value}
    return float(bool(wanted & actual)) if wanted and actual else None


def _salary_score(vacancy: dict, filters: SearchFilters) -> float | None:
    if not (filters.salary_from or filters.salary_to):
        return None
    salary = vacancy.get("salary") or {}
    if salary.get("currency") != filters.currency:
        # Не сравниваем разные валюты без курса
        return None
    low, high = salary.get("from"), salary.get("to")
    checks = []
    if filters.salary_from:
        if high is not None and high < filters.salary_from:
            checks.append(0.0)
        elif low is not None and low >= filters.salary_from:
            checks.append(1.0)
        elif high is not None:
            checks.append(0.5)
    if filters.salary_to:
        if low is not None and low > filters.salary_to:
            checks.append(0.0)
        elif high is not None and high <= filters.salary_to:
            checks.append(1.0)
        elif low is not None:
            checks.append(0.5)
    return _mean(checks)


def _conditions(vacancy: dict, filters: SearchFilters) -> float | None:
    schedule = _ids(vacancy.get("schedule"))
    formats = _ids(vacancy.get("work_format"))
    wanted_formats = set().union(*(WORK_FORMATS.get(label, set()) for label in filters.workformat))
    # Старые карточки сообщают об удалёнке только в schedule
    if not formats and "remote" in schedule:
        formats = {"remote"}
    if "remote" in formats:
        schedule.add("remote")
    checks = [
        _choice_score(filters.exp, EXPERIENCE, _ids(vacancy.get("experience"))),
        _choice_score(filters.schedule, SCHEDULE, schedule),
        float(bool(wanted_formats & formats)) if wanted_formats and formats else None,
        _salary_score(vacancy, filters),
    ]
    city = (vacancy.get("area") or {}).get("name")
    remote_requested = "Удалённо" in filters.schedule or "Удалённо" in filters.workformat
    if filters.city and city and not remote_requested:
        checks.append(float(normalize(filters.city) == normalize(city)))
    return _mean([value for value in checks if value is not None])


def _role(features: VacancyFeatures, filters: SearchFilters) -> float | None:
    checks = []
    words = set(re.findall(r"[\w+#.]+", normalize(filters.specialization)))
    if words and features.title:
        checks.append(sum(_contains(features.title, word) for word in words) / len(words))
    if filters.find_key_words and features.text.strip():
        checks.append(sum(_contains(features.text, normalize(term))
                          for term in filters.find_key_words) / len(filters.find_key_words))
    return _mean(checks)


def _history(features: VacancyFeatures, profile: RatingProfile, vacancy_id: str,
             now: datetime) -> tuple[float, float] | None:
    """Возвращает предпочтение и вес с учётом частоты, давности и силы реакций"""
    positive = negative = confidence = 0.0
    matches: dict[str, float] = {}
    for reaction in profile.reactions:
        # Не оцениваем вакансию по её собственной реакции.
        if reaction.vacancy_id == vacancy_id or not reaction.skills or reaction.action not in {"like", "skip"}:
            continue
        created = reaction.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        days = max(0.0, (now - created).total_seconds() / 86400)
        strength = 2 ** (-days / HALF_LIFE_DAYS)
        if reaction.action == "skip":
            strength *= SKIP_WEIGHT
        confidence += strength
        # Каждая реакция имеет ограниченный вклад независимо от числа тегов.
        for skill in reaction.skills:
            if skill not in matches:
                matches[skill] = features.match(skill)
        coverage = sum(matches[skill] for skill in reaction.skills) / len(reaction.skills)
        if reaction.action == "like":
            positive += strength * coverage
        else:
            negative += strength * coverage
    if confidence < 0.01:
        return None
    bias = (positive - negative) / (1 + positive + negative)
    return bias, HISTORY_WEIGHT * min(1.0, confidence)


def rate_vacancy(vacancy: dict, profile: RatingProfile, *, check_strict: bool = True,
                 now: datetime | None = None) -> Rating:
    """Возвращает процент по доступным данным и отдельно результат строгого фильтра"""
    features = VacancyFeatures.from_vacancy(vacancy)
    filters = profile.filters
    stack = {normalize_skill(skill) for skill in filters.user_tech_stack}
    matches = [features.match(skill) for skill in stack]
    if check_strict and filters.strict_stack_filter and matches:
        if sum(match > 0 for match in matches) * 2 < len(matches):
            return Rating(None, eligible=False)

    parts = []
    if matches and (features.skills or features.text.strip()):
        parts.append((_mean(matches), STACK_WEIGHT))
    role = _role(features, filters)
    if role is not None:
        parts.append((role, ROLE_WEIGHT))
    conditions = _conditions(vacancy, filters)
    if conditions is not None:
        parts.append((conditions, CONDITIONS_WEIGHT))
    history = _history(features, profile, str(vacancy.get("id") or ""), now or datetime.now(UTC))
    if not (features.skills or features.text.strip()):
        history = None
    if not parts and history is None:
        return Rating(None)

    weight = sum(weight for _, weight in parts)
    base = sum(value * weight for value, weight in parts) / weight if weight else 0.5
    if history is not None:
        bias, history_weight = history
        # Нейтральная история сохраняет базовый рейтинг, лайки не уменьшают его,
        # а скипы не повышают. При отсутствии фильтров стартуем с нейтральных 50%
        preference = base + bias * (1 - base if bias >= 0 else base)
        base = (base * weight + preference * history_weight) / (weight + history_weight)
    return Rating(round(100 * max(0.0, min(1.0, base))))
