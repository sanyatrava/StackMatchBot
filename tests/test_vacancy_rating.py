from datetime import UTC, datetime, timedelta

import pytest

from bot.domain.search_filters import SearchFilters
from bot.domain.vacancy_rating import RatingProfile, Reaction, rate_vacancy
from bot.services import vacancy_ranking

NOW = datetime(2026, 12, 25, tzinfo=UTC)


def vacancy(*skills, **data):
    return {"id": "current", "name": "Разработчик",
            "key_skills": [{"name": skill} for skill in skills], **data}


def reaction(action="like", skill="python", days=0, vacancy_id="other"):
    return Reaction(vacancy_id, action, frozenset({skill}), NOW - timedelta(days=days))


def score(data, filters=SearchFilters(), reactions=()):
    return rate_vacancy(data, RatingProfile(filters, reactions), now=NOW).percent


def test_cold_start_and_zero_are_different():
    assert score(vacancy("Python")) is None
    assert score(vacancy("Java"), SearchFilters(user_tech_stack=("Python",))) == 0


def test_stack_coverage_and_aliases():
    filters = SearchFilters(user_tech_stack=("PostgreSQL", "Java", "Docker", "C++"))
    assert score(vacancy("Postgres", "JavaScript", "Docker", "C++"), filters) == 75
    assert score(vacancy("JavaScript", "C#"), SearchFilters(user_tech_stack=("Java", "C"))) == 0
    assert score(vacancy("Node.js"), SearchFilters(user_tech_stack=("JavaScript",))) == 0
    assert score(vacancy(description="<p>Python &amp; Docker</p>"),
                 SearchFilters(user_tech_stack=("Python", "Docker"))) == 75


def test_strict_filter_distinguishes_excluded_from_zero():
    profile = RatingProfile(SearchFilters(user_tech_stack=("Python", "Docker"), strict_stack_filter=True))
    assert not rate_vacancy(vacancy("Excel"), profile).eligible
    assert rate_vacancy(vacancy("Python"), profile).eligible
    assert rate_vacancy(vacancy("Excel"), profile, check_strict=False).eligible
    assert rate_vacancy(vacancy(description="Python"), profile).eligible


def test_conditions_and_role_without_stack():
    filters = SearchFilters(specialization="Python разработчик", city="Москва",
                            salary_from=100_000, workformat=("Удалённо",))
    data = {"name": "Python разработчик", "area": {"name": "Казань"},
            "salary": {"from": 120_000, "currency": "RUR"},
            "work_format": [{"id": "REMOTE"}]}
    assert score(data, filters) == 100
    data["work_format"] = [{"id": "HYBRID"}]
    assert score(data, filters) < 100
    assert score({"name": "Python разработчик"}, filters) == 100
    assert score({"salary": {"from": 1000, "currency": "USD"}},
                 SearchFilters(salary_from=100_000)) is None


def test_feedback_frequency_decay_neutral_and_weak_skip():
    data = vacancy("Python")
    one = score(data, reactions=(reaction(),))
    many = score(data, reactions=tuple(reaction(vacancy_id=str(i)) for i in range(5)))
    skip = score(data, reactions=(reaction("skip"),))
    old = score(data, reactions=(reaction(days=45),))
    neutral = score(data, reactions=(reaction("view"),))
    assert many > one > old > 50 > skip
    assert one - 50 > 50 - skip
    assert neutral is None
    assert score(data, reactions=(reaction(vacancy_id="current"),)) is None


def test_feedback_does_not_reverse_direction_or_invent_match():
    filters = SearchFilters(user_tech_stack=("Python", "Docker"))
    data = vacancy("Python")
    baseline = score(data, filters)
    assert score(data, filters, (reaction(),)) > baseline
    assert score(data, filters, (reaction("skip"),)) < baseline
    assert score(data, filters, (reaction(skill="go"),)) == baseline
    assert score(vacancy("Python", "Docker"), filters, (reaction(),)) == 100
    assert score(data, filters, (reaction("skip"),)) > 40


@pytest.mark.asyncio
async def test_daily_selection_full_details_and_strict(monkeypatch):
    from unittest.mock import AsyncMock

    data = [{"id": str(i), "name": "Разработчик"} for i in range(25)]
    async def details(vac, session):
        vac["key_skills"] = [{"name": "Python"}] if int(vac["id"]) % 2 else [{"name": "Excel"}]
        vac["_details_loaded"] = True

    loader = AsyncMock(side_effect=details)
    monkeypatch.setattr(vacancy_ranking, "load_details", loader)
    profile = RatingProfile(SearchFilters(user_tech_stack=("Python",), strict_stack_filter=True))
    top = await vacancy_ranking.select_daily_vacancies(data, profile, None)
    assert len(top) == 5
    assert all(vac["calculated_score"] == 100 and int(vac["id"]) % 2 for vac in top)
    assert loader.await_count == 20
    assert all("_details_loaded" not in vac for vac in top)
