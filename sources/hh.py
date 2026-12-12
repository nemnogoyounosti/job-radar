"""Сборщик вакансий с hh.ru и Зарплата.ру.

Поддерживает 2 режима:
1. Официальный REST API (https://api.hh.ru/vacancies с параметром host=hh.ru / host=zarplata.ru),
   если в .env задан HH_ACCESS_TOKEN.
2. Автоматический SSR-режим (извлечение встроенного JSON <template id="HH-Lux-InitialState">
   со страниц поиска hh.ru и zarplata.ru) — работает без токена и модерации приложения.
"""

from __future__ import annotations

import json
import logging
import time

import requests
from bs4 import BeautifulSoup

from sources.base import Vacancy, interleave_groups

logger = logging.getLogger(__name__)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


def _format_salary(sal: dict | None) -> str:
    if not sal:
        return "Не указана"
    s_from = sal.get("from")
    s_to = sal.get("to")
    curr = sal.get("currency") or sal.get("currencyCode") or "RUR"
    if s_from and s_to:
        return f"{s_from:,}–{s_to:,} {curr}".replace(",", " ")
    if s_from:
        return f"от {s_from:,} {curr}".replace(",", " ")
    if s_to:
        return f"до {s_to:,} {curr}".replace(",", " ")
    return "Не указана"


def _fetch_via_api(
    source_name: str,
    host: str,
    queries: list[str],
    access_token: str,
    max_items: int,
    remote_only: bool,
) -> list[Vacancy] | None:
    """Официальный единый API api.hh.ru с параметром host (hh.ru / zarplata.ru)."""
    headers = {
        "User-Agent": "VacancyRadarPortfolio/1.0 (https://github.com/nemnogoyounosti)",
        "Authorization": f"Bearer {access_token}",
    }
    groups: list[list[Vacancy]] = []
    seen_ids: set[str] = set()

    per_query = max(4, (max_items + len(queries) - 1) // max(len(queries), 1))

    for query in queries:
        query_items: list[Vacancy] = []
        params = {
            "host": host,
            "text": query,
            "search_field": "name",
            "per_page": min(per_query * 2, 20),
            "order_by": "publication_time",
            "period": 3,
        }
        if remote_only:
            params["schedule"] = "remote"

        try:
            resp = requests.get("https://api.hh.ru/vacancies", params=params, headers=headers, timeout=12)
            if resp.status_code == 403:
                return None  # Переключимся на SSR-режим
            resp.raise_for_status()
            items = resp.json().get("items", [])
        except Exception as exc:
            logger.warning("%s (API): ошибка по запросу '%s': %s", source_name, query, exc)
            continue

        for item in items:
            if len(query_items) >= per_query:
                break
            ext_id = str(item.get("id") or "").strip()
            if not ext_id or ext_id in seen_ids:
                continue
            seen_ids.add(ext_id)

            snippet = item.get("snippet") or {}
            desc = f"Требования: {snippet.get('requirement') or ''} Обязанности: {snippet.get('responsibility') or ''}".strip()
            area = (item.get("area") or {}).get("name") or "Не указан"
            schedule = (item.get("schedule") or {}).get("name") or ""
            location = f"{area} ({schedule})" if schedule else area

            query_items.append(
                Vacancy(
                    source=source_name,
                    external_id=ext_id,
                    title=str(item.get("name") or "Без названия").strip(),
                    company=str((item.get("employer") or {}).get("name") or "Не указана").strip(),
                    url=str(item.get("alternate_url") or ""),
                    salary=_format_salary(item.get("salary")),
                    location=location,
                    published_at=str(item.get("published_at") or ""),
                    description=desc[:2500],
                )
            )
        if query_items:
            groups.append(query_items)
    return interleave_groups(groups)


def _fetch_via_ssr(
    source_name: str,
    web_base: str,
    queries: list[str],
    max_items: int,
    remote_only: bool,
) -> list[Vacancy]:
    """Извлекает вакансии из встроенного SSR-JSON <template id='HH-Lux-InitialState'>."""
    groups: list[list[Vacancy]] = []
    seen_ids: set[str] = set()

    per_query = max(4, (max_items + len(queries) - 1) // max(len(queries), 1))

    for query in queries:
        query_items: list[Vacancy] = []
        params = {
            "text": query,
            "search_field": "name",
            "items_on_page": min(per_query * 2, 20),
            "order_by": "publication_time",
            "search_period": 3,
        }
        if remote_only:
            params["schedule"] = "remote"

        try:
            resp = requests.get(f"{web_base}/search/vacancy", params=params, headers=BROWSER_HEADERS, timeout=15)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            tpl = soup.find("template", id="HH-Lux-InitialState")
            if not tpl or not tpl.text:
                logger.warning("%s (SSR): не найден HH-Lux-InitialState по запросу '%s'", source_name, query)
                continue
            data = json.loads(tpl.text)
            vacs = (data.get("vacancySearchResult") or {}).get("vacancies") or []
        except Exception as exc:
            logger.warning("%s (SSR): ошибка по запросу '%s': %s", source_name, query, exc)
            continue

        for item in vacs:
            if len(query_items) >= per_query:
                break
            ext_id = str(item.get("vacancyId") or item.get("id") or "").strip()
            if not ext_id or ext_id in seen_ids:
                continue
            seen_ids.add(ext_id)

            title = str(item.get("name") or "Без названия").strip()
            company = str((item.get("company") or {}).get("name") or "Не указана").strip()
            url = str((item.get("links") or {}).get("desktop") or f"{web_base}/vacancy/{ext_id}")
            area = str((item.get("area") or {}).get("name") or "Не указан").strip()

            props = item.get("vacancyProperties") or {}
            # Формируем описание из сниппета и свойств вакансии
            snippet = item.get("snippet") or {}
            req_txt = str(snippet.get("req") or "").strip()
            resp_txt = str(snippet.get("resp") or "").strip()
            desc_parts = [p for p in [f"Требования: {req_txt}" if req_txt else "", f"Обязанности: {resp_txt}" if resp_txt else ""] if p]
            if not desc_parts:
                desc_parts = [f"Вакансия: {title}", f"Компания: {company}", f"Город: {area}"]
            if props.get("properties"):
                desc_parts.append("Формат: " + ", ".join(str(x) for x in props["properties"]))

            pub_time = (item.get("publicationTime") or {}).get("$") or ""

            query_items.append(
                Vacancy(
                    source=source_name,
                    external_id=ext_id,
                    title=title,
                    company=company,
                    url=url,
                    salary=_format_salary(item.get("compensation")),
                    location=area,
                    published_at=str(pub_time),
                    description=" | ".join(desc_parts)[:2500],
                )
            )
        if query_items:
            groups.append(query_items)
        time.sleep(0.25)

    return interleave_groups(groups)


def _fetch_hh_family(
    source_name: str,
    host: str,
    web_base: str,
    queries: list[str],
    access_token: str = "",
    max_items: int = 15,
    remote_only: bool = False,
) -> list[Vacancy]:
    if access_token:
        api_res = _fetch_via_api(source_name, host, queries, access_token, max_items, remote_only)
        if api_res is not None:
            logger.info("%s (API): собрано %d вакансий", source_name, len(api_res))
            return api_res
        logger.info("%s: API вернул 403, переключаемся на SSR-режим.", source_name)

    ssr_res = _fetch_via_ssr(source_name, web_base, queries, max_items, remote_only)
    logger.info("%s (SSR): собрано %d вакансий", source_name, len(ssr_res))
    return ssr_res


def fetch_hh(queries: list[str], access_token: str = "", max_items: int = 15, remote_only: bool = False) -> list[Vacancy]:
    return _fetch_hh_family("hh", "hh.ru", "https://hh.ru", queries, access_token, max_items, remote_only)


def fetch_zarplata(queries: list[str], access_token: str = "", max_items: int = 15, remote_only: bool = False) -> list[Vacancy]:
    return _fetch_hh_family("zarplata", "zarplata.ru", "https://www.zarplata.ru", queries, access_token, max_items, remote_only)
