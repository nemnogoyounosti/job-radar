"""Сборщик вакансий с Geekjob.ru (публичный JSON API).

Забирает сразу 3 страницы общей свежей ленты (до 300 последних IT/Digital-вакансий за ~0.8 сек)
и фильтрует их локально по нашему регистронезависимому словарю корней и границ слов.
Это гарантирует, что мы не пропустим ни русские, ни английские заголовки (например,
'AI-first Developer', 'Vibe Coder', 'Prompt Engineer', 'WordPress / Tilda').
Полный текст описания затем подгружается модулем sources/enricher.py.
"""

from __future__ import annotations

import logging

import requests

from sources.base import Vacancy, compile_keyword_patterns, matches_keywords

logger = logging.getLogger(__name__)

FEED_URL = "https://geekjob.ru/json/find/vacancy"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def fetch_geekjob(
    keywords: list[str],
    max_items: int = 80,
    remote_only: bool = False,
    pages: int = 5,
) -> list[Vacancy]:
    compiled = compile_keyword_patterns(keywords)
    results: list[Vacancy] = []
    seen_ids: set[str] = set()

    for page in range(1, pages + 1):
        params: dict[str, str | int] = {"page": page}
        if remote_only:
            params["rf"] = 1
        try:
            resp = requests.get(FEED_URL, params=params, headers=HEADERS, timeout=12)
            resp.raise_for_status()
            payload = resp.json()
            data = payload.get("data") or []
        except Exception as exc:
            logger.warning("Geekjob: ошибка загрузки страницы %d: %s", page, exc)
            break

        if not data:
            break

        for item in data:
            if len(results) >= max_items:
                break
            ext_id = str(item.get("id") or "").strip()
            if not ext_id or ext_id in seen_ids:
                continue

            title = str(item.get("position") or "Без названия").strip()
            tags_str = " ".join(str(x) for x in (item.get("tags") or []) if x)
            searchable = f"{title} {tags_str}"
            if not matches_keywords(searchable, compiled):
                continue

            seen_ids.add(ext_id)
            company_obj = item.get("company") or {}
            company = str(company_obj.get("name") or "Не указана").strip()
            salary = str(item.get("salary") or "").strip() or "Не указана"
            city = str(item.get("city") or "").strip()
            fmt_obj = item.get("jobFormat") or {}
            is_remote = bool(item.get("remote") or fmt_obj.get("remote"))
            is_inhouse = bool(fmt_obj.get("inhouse"))

            if is_remote and city:
                location = f"{city} (Удалённо)"
            elif is_remote:
                location = "Удалённо"
            elif city and is_inhouse:
                location = f"{city} (Офис)"
            else:
                location = city or "Не указан"

            pub_obj = item.get("log") or {}
            published_at = str(pub_obj.get("modify") or "").strip()
            vacancy_url = f"https://geekjob.ru/vacancy/{ext_id}"

            desc_parts = [
                f"Позиция: {title}",
                f"Компания: {company}",
                f"Формат/город: {location}",
                f"Зарплата: {salary}",
            ]
            if tags_str:
                desc_parts.append(f"Теги: {tags_str}")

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
        if len(results) >= max_items:
            break

    logger.info("Geekjob: собрано %d подходящих вакансий (проверено до %d стр.)", len(results), pages)
    return results
