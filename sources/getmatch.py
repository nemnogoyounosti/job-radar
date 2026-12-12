"""Сборщик вакансий с Getmatch.ru (публичный JSON API с пагинацией)."""

from __future__ import annotations

import logging

import requests

from sources.base import Vacancy, clean_html, compile_keyword_patterns, matches_keywords

logger = logging.getLogger(__name__)

API_URL = "https://getmatch.ru/api/offers"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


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


def fetch_getmatch(queries: list[str], max_items: int = 40, remote_only: bool = False) -> list[Vacancy]:
    """Забирает до 150 свежих IT-вакансий с Getmatch (3 страницы) и фильтрует по заголовку и стеку."""
    offers: list[dict] = []
    for offset in (0, 50, 100):
        try:
            resp = requests.get(API_URL, params={"limit": 50, "offset": offset}, headers=HEADERS, timeout=12)
            resp.raise_for_status()
            batch = resp.json().get("offers") or []
            if not batch:
                break
            offers.extend(batch)
        except Exception as exc:
            logger.warning("Getmatch: ошибка загрузки (offset=%d): %s", offset, exc)
            break

    compiled_keywords = compile_keyword_patterns(queries)
    results: list[Vacancy] = []
    seen_ids: set[str] = set()

    for item in offers:
        if len(results) >= max_items:
            break

        ext_id = str(item.get("id") or "").strip()
        if not ext_id or ext_id in seen_ids:
            continue

        title = str(item.get("position") or "").strip()
        stack = " ".join(str(t) for t in (item.get("stack") or []))
        # Фильтруем по заголовку + стеку (чтобы случайное слово 'git' в тексте Go-бэкендера не тянуло мусор)
        if not matches_keywords(f"{title} {stack}", compiled_keywords):
            continue

        is_remote = "remote" in str(item.get("remote_options") or "").lower()
        if remote_only and not is_remote:
            continue

        seen_ids.add(ext_id)
        desc = clean_html(str(item.get("offer_description") or ""))
        company = str(item.get("company_name") or "Не указана").strip()
        url_path = str(item.get("url") or f"/vacancies/{ext_id}")
        full_url = url_path if url_path.startswith("http") else f"https://getmatch.ru{url_path}"
        cities = ", ".join(item.get("cities") or [])
        if is_remote and cities:
            location = f"{cities} (Удалённо)"
        elif is_remote:
            location = "Удалённо"
        else:
            location = cities or "Не указан"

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
                description=f"Стек: {stack}. {desc}"[:3000],
            )
        )

    logger.info("Getmatch: собрано %d вакансий (из %d проверенных)", len(results), len(offers))
    return results
