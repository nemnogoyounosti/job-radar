"""Сборщик вакансий с Geekjob.ru (публичный JSON API)."""

from __future__ import annotations

import logging
from urllib.parse import quote_plus

import requests

from sources.base import Vacancy

logger = logging.getLogger(__name__)

API_URL = "https://geekjob.ru/json/find/vacancy?page=1&qs={query}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; JobRadar/1.0)"}


def fetch_geekjob(queries: list[str], max_items: int = 15, remote_only: bool = False) -> list[Vacancy]:
    results: list[Vacancy] = []
    seen_ids: set[str] = set()

    per_query = max(4, (max_items + len(queries) - 1) // max(len(queries), 1))

    for query in queries:
        url = API_URL.format(query=quote_plus(query))
        if remote_only:
            url += "&rf=1"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=12)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("Geekjob: ошибка по запросу '%s': %s", query, exc)
            continue

        added_for_query = 0
        for item in payload.get("data", []):
            if added_for_query >= per_query:
                break
            ext_id = str(item.get("id") or "").strip()
            if not ext_id or ext_id in seen_ids:
                continue
            seen_ids.add(ext_id)
            added_for_query += 1

            title = str(item.get("position") or "Без названия").strip()
            company_obj = item.get("company") or {}
            company = str(company_obj.get("name") or "Не указана").strip()
            salary = str(item.get("salary") or "").strip() or "Не указана"
            city = str(item.get("city") or "").strip()
            is_remote = bool(item.get("remote"))
            location = "Удалённо" if is_remote else (city or "Не указан")
            if is_remote and city:
                location = f"Удалённо ({city})"

            pub_obj = item.get("log") or {}
            published_at = str(pub_obj.get("modify") or "").strip()
            vacancy_url = f"https://geekjob.ru/vacancy/{ext_id}"

            # Собираем краткое описание из доступных полей карточки
            desc_parts = [
                f"Позиция: {title}",
                f"Компания: {company}",
                f"Формат/город: {location}",
                f"Зарплата: {salary}",
            ]
            if item.get("level"):
                desc_parts.append(f"Уровень: {item['level']}")

            results.append(
                Vacancy(
                    source="geekjob",
                    external_id=ext_id,
                    title=title,
                    company=company,
                    url=vacancy_url,
                    salary=salary,
                    location=location,
                    published_at=published_at,
                    description=" | ".join(desc_parts),
                )
            )

    logger.info("Geekjob: собрано %d вакансий", len(results))
    return results
