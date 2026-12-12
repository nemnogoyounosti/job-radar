"""Сборщик вакансий с Getmatch.ru (публичный JSON API)."""

from __future__ import annotations

import logging

import requests

from sources.base import Vacancy, clean_html

logger = logging.getLogger(__name__)

API_URL = "https://getmatch.ru/api/offers"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; JobRadar/1.0)"}


def _format_salary(item: dict) -> str:
    s_from = item.get("salary_display_from")
    s_to = item.get("salary_display_to")
    curr = item.get("salary_currency") or "RUB"
    if s_from and s_to:
        return f"{s_from:,}–{s_to:,} {curr}".replace(",", " ")
    if s_from:
        return f"от {s_from:,} {curr}".replace(",", " ")
    if s_to:
        return f"до {s_to:,} {curr}".replace(",", " ")
    return "Не указана"


def fetch_getmatch(queries: list[str], max_items: int = 15, remote_only: bool = False) -> list[Vacancy]:
    """Забирает свежие IT-вакансии с Getmatch и фильтрует по ключевым словам."""
    try:
        resp = requests.get(API_URL, params={"limit": 50}, headers=HEADERS, timeout=12)
        resp.raise_for_status()
        offers = resp.json().get("offers", [])
    except Exception as exc:
        logger.warning("Getmatch: ошибка загрузки: %s", exc)
        return []

    # Разбиваем запросы на отдельные значимые слова для мягкого поиска по карточке
    keywords = {
        word.lower()
        for q in queries
        for word in q.split()
        if len(word) >= 2
    }

    results: list[Vacancy] = []
    for item in offers:
        if len(results) >= max_items:
            break

        title = str(item.get("position") or "").strip()
        stack = " ".join(str(t) for t in (item.get("stack") or []))
        desc = clean_html(str(item.get("offer_description") or ""))
        searchable = f"{title} {stack} {desc}".lower()

        if keywords and not any(kw in searchable for kw in keywords):
            continue

        is_remote = "remote" in str(item.get("remote_options") or "").lower()
        if remote_only and not is_remote:
            continue

        ext_id = str(item.get("id") or "").strip()
        if not ext_id:
            continue

        company = str(item.get("company_name") or "Не указана").strip()
        url_path = str(item.get("url") or f"/vacancies/{ext_id}")
        full_url = url_path if url_path.startswith("http") else f"https://getmatch.ru{url_path}"
        cities = ", ".join(item.get("cities") or [])
        location = "Удалённо" if is_remote else (cities or "Не указан")

        results.append(
            Vacancy(
                source="getmatch",
                external_id=ext_id,
                title=title or "Без названия",
                company=company,
                url=full_url,
                salary=_format_salary(item),
                location=location,
                published_at=str(item.get("published_at") or ""),
                description=f"Стек: {stack}. {desc}"[:2500],
            )
        )

    logger.info("Getmatch: собрано %d вакансий", len(results))
    return results
