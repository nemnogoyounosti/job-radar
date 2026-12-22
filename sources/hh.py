"""Сборщик вакансий с hh.ru и Зарплата.ру.

Поддерживает:
1. Двухрежимный поиск запросов:
   - queries (названия ролей) -> поиск строго в заголовке (search_field='name'), без мусора;
   - fulltext_queries (редкие AI-инструменты: Cursor, Lovable, Claude Code, вайбкодинг и др.) ->
     поиск по всему тексту описания, чтобы находить вакансии, где AI-стек указан внутри текста.
2. Официальный REST API (при наличии HH_ACCESS_TOKEN) и автоматический SSR-режим без токена.
"""

from __future__ import annotations

import json
import logging
import re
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


NSK_AREA_ID = 4
NSK_LOCAL_QUERIES = (
    "верстальщик",
    "веб-разработчик",
    "разработчик сайтов",
    "администратор сайта",
    "контент-менеджер сайта",
    "Tilda",
    "AI",
)
NSK_AREA_MARKERS = ("новосибирск", "бердск", "кольцово", "академгородок")


def _title_matches_query(title: str, query: str) -> bool:
    """Проверяет, что заголовок реально содержит все токены запроса (защита от размытой выдачи hh.ru)."""
    t_norm = (title or "").lower().replace("ё", "е")
    q_norm = (query or "").lower().replace("ё", "е")
    tokens = re.findall(r"[a-zа-я0-9]+", q_norm)
    if not tokens:
        return True
    for tok in tokens:
        if len(tok) <= 3:
            if not re.search(rf"(?<![a-zа-я0-9]){re.escape(tok)}(?![a-zа-я0-9])", t_norm):
                return False
        elif len(tok) == 4:
            if tok not in t_norm:
                return False
        else:
            stem = tok[: max(6, len(tok) - 2)] if len(tok) >= 8 else tok[: max(4, len(tok) - 2)]
            if stem not in t_norm:
                return False
    return True


def _build_query_plan(queries: list[str], fulltext_queries: list[str] | None) -> list[tuple[str, bool]]:
    """Возвращает список (текст_запроса, искать_только_в_заголовке)."""
    plan: list[tuple[str, bool]] = [(q, True) for q in queries if q]
    for fq in (fulltext_queries or []):
        if fq:
            plan.append((fq, False))
    return plan


def _fetch_via_api(
    source_name: str,
    host: str,
    query_plan: list[tuple[str, bool]],
    access_token: str,
    max_items: int,
    remote_only: bool,
) -> list[Vacancy] | None:
    headers = {
        "User-Agent": "VacancyRadarPortfolio/1.0 (https://github.com/nemnogoyounosti)",
        "Authorization": f"Bearer {access_token}",
    }
    groups: list[list[Vacancy]] = []
    seen_ids: set[str] = set()
    per_query = max(3, (max_items + len(query_plan) - 1) // max(len(query_plan), 1))

    # Проход 1: удалёнка по всем запросам; Проход 2: офис/гибрид строго в Новосибирске (area=4)
    passes: list[tuple[str, bool, int, int, int | None, bool]] = [
        (q, title_only, per_query, 3, None, True) for q, title_only in query_plan
    ]
    if not remote_only:
        for lq in NSK_LOCAL_QUERIES:
            passes.append((lq, True, 2, 7, NSK_AREA_ID, False))

    for query, title_only, limit_q, period_days, area_id, force_remote in passes:
        query_items: list[Vacancy] = []
        params: dict[str, str | int] = {
            "text": query,
            "per_page": min(limit_q * 2, 20),
            "order_by": "publication_time",
            "period": period_days,
        }
        if area_id is not None:
            params["area"] = area_id
        else:
            params["host"] = host
        if title_only:
            params["search_field"] = "name"
        if force_remote:
            params["schedule"] = "remote"

        try:
            resp = requests.get("https://api.hh.ru/vacancies", params=params, headers=headers, timeout=12)
            if resp.status_code == 403:
                return None
            resp.raise_for_status()
            items = resp.json().get("items", [])
        except Exception as exc:
            logger.warning("%s (API): ошибка по запросу '%s': %s", source_name, query, exc)
            continue

        for item in items:
            if len(query_items) >= limit_q:
                break
            ext_id = str(item.get("id") or "").strip()
            if not ext_id or ext_id in seen_ids:
                continue

            title = str(item.get("name") or "Без названия").strip()
            area = (item.get("area") or {}).get("name") or "Не указан"
            if title_only and not _title_matches_query(title, query):
                continue
            if area_id == NSK_AREA_ID and not any(c in area.lower() for c in NSK_AREA_MARKERS):
                continue
            seen_ids.add(ext_id)

            snippet = item.get("snippet") or {}
            desc = f"Требования: {snippet.get('requirement') or ''} Обязанности: {snippet.get('responsibility') or ''}".strip()
            schedule = (item.get("schedule") or {}).get("name") or ""
            work_fmt = ", ".join((wf.get("name") or "") for wf in (item.get("work_format") or []) if wf.get("name"))
            fmt_label = work_fmt or schedule or ("Удалённо" if force_remote else "")
            location = f"{area} ({fmt_label})" if fmt_label else area

            query_items.append(
                Vacancy(
                    source=source_name,
                    external_id=ext_id,
                    title=title,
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


def _extract_ssr_work_format(item: dict) -> str:
    """Достаёт пометку удалёнки/гибрида из SSR-карточки hh.ru / zarplata.ru."""
    raw_dump = json.dumps(item.get("workFormats") or item.get("vacancyProperties") or {}, ensure_ascii=False).lower()
    if "remote" in raw_dump or "удал" in raw_dump:
        return "Удалённо"
    if "hybrid" in raw_dump or "гибрид" in raw_dump:
        return "Гибрид"
    if bool(item.get("@remoteWork") or item.get("remoteWork")):
        return "Удалённо"
    return ""


def _fetch_via_ssr(
    source_name: str,
    web_base: str,
    query_plan: list[tuple[str, bool]],
    max_items: int,
    remote_only: bool,
) -> list[Vacancy]:
    groups: list[list[Vacancy]] = []
    seen_ids: set[str] = set()
    per_query = max(3, (max_items + len(query_plan) - 1) // max(len(query_plan), 1))

    # Проход 1: удалёнка по всем запросам (не тратим слоты на офисы в чужих городах);
    # Проход 2: локальный офис/гибрид строго в Новосибирске (area=4)
    passes: list[tuple[str, bool, int, int, int | None, bool]] = [
        (q, title_only, per_query, 3, None, True) for q, title_only in query_plan
    ]
    if not remote_only:
        for lq in NSK_LOCAL_QUERIES:
            passes.append((lq, True, 2, 7, NSK_AREA_ID, False))

    for query, title_only, limit_q, period_days, area_id, force_remote in passes:
        query_items: list[Vacancy] = []
        params: dict[str, str | int] = {
            "text": query,
            "items_on_page": min(limit_q * 2, 20),
            "order_by": "publication_time",
            "search_period": period_days,
        }
        if title_only:
            params["search_field"] = "name"
        if force_remote:
            params["schedule"] = "remote"
        if area_id is not None:
            params["area"] = area_id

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
            if len(query_items) >= limit_q:
                break
            ext_id = str(item.get("vacancyId") or item.get("id") or "").strip()
            if not ext_id or ext_id in seen_ids:
                continue

            title = str(item.get("name") or "Без названия").strip()
            area = str((item.get("area") or {}).get("name") or "Не указан").strip()
            if title_only and not _title_matches_query(title, query):
                continue
            if area_id == NSK_AREA_ID and not any(c in area.lower() for c in NSK_AREA_MARKERS):
                continue
            seen_ids.add(ext_id)

            company = str((item.get("company") or {}).get("name") or "Не указана").strip()
            url = str((item.get("links") or {}).get("desktop") or f"{web_base}/vacancy/{ext_id}")
            fmt = _extract_ssr_work_format(item) or ("Удалённо" if force_remote else "")
            location = f"{area} ({fmt})" if fmt else area

            snippet = item.get("snippet") or {}
            req_txt = str(snippet.get("req") or "").strip()
            resp_txt = str(snippet.get("resp") or "").strip()
            desc_parts = [p for p in [f"Требования: {req_txt}" if req_txt else "", f"Обязанности: {resp_txt}" if resp_txt else ""] if p]
            if not desc_parts:
                desc_parts = [f"Вакансия: {title}", f"Компания: {company}", f"Локация: {location}"]

            pub_time = (item.get("publicationTime") or {}).get("$") or ""

            query_items.append(
                Vacancy(
                    source=source_name,
                    external_id=ext_id,
                    title=title,
                    company=company,
                    url=url,
                    salary=_format_salary(item.get("compensation")),
                    location=location,
                    published_at=str(pub_time),
                    description=" | ".join(desc_parts)[:2500],
                )
            )
        if query_items:
            groups.append(query_items)
        time.sleep(0.2)

    return interleave_groups(groups)


def _fetch_hh_family(
    source_name: str,
    host: str,
    web_base: str,
    queries: list[str],
    fulltext_queries: list[str] | None = None,
    access_token: str = "",
    max_items: int = 90,
    remote_only: bool = False,
) -> list[Vacancy]:
    plan = _build_query_plan(queries, fulltext_queries)
    if access_token:
        api_res = _fetch_via_api(source_name, host, plan, access_token, max_items, remote_only)
        if api_res is not None:
            logger.info("%s (API): собрано %d вакансий", source_name, len(api_res))
            return api_res
        logger.info("%s: API вернул 403, переключаемся на SSR-режим.", source_name)

    ssr_res = _fetch_via_ssr(source_name, web_base, plan, max_items, remote_only)
    logger.info("%s (SSR): собрано %d вакансий", source_name, len(ssr_res))
    return ssr_res


def fetch_hh(
    queries: list[str],
    access_token: str = "",
    max_items: int = 90,
    remote_only: bool = False,
    fulltext_queries: list[str] | None = None,
) -> list[Vacancy]:
    return _fetch_hh_family("hh", "hh.ru", "https://hh.ru", queries, fulltext_queries, access_token, max_items, remote_only)


def fetch_zarplata(
    queries: list[str],
    access_token: str = "",
    max_items: int = 90,
    remote_only: bool = False,
    fulltext_queries: list[str] | None = None,
) -> list[Vacancy]:
    return _fetch_hh_family(
        "zarplata", "zarplata.ru", "https://www.zarplata.ru", queries, fulltext_queries, access_token, max_items, remote_only
    )
