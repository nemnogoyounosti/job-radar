"""Сборщик вакансий с hh.ru и Зарплата.ру.

Поддерживает:
1. Трёхслойный сбор под приоритет HTML / вёрстки и сайтов:
   - Слой 1 (главный для hh.ru): широкий поиск 'HTML', 'верстка', 'CSS', 'Tilda' внутри ролей
     «Программист, разработчик» (role=96) и «Контент-менеджер» (role=3) за 30 дней (удалённо + Новосибирск);
   - Слой 2: поиск по названиям ролей (queries) за 14 дней (удалённо + Новосибирск) с защитой от размытой выдачи;
   - Слой 3: точечные AI-маркеры (fulltext_queries) внутри IT-роли 96 за 7 дней.
2. Встроенную дедупликацию спам-клонов одной компании и префильтр стоп-слов до лимита выборки,
   чтобы слоты не сгорали на Senior/Java/1С/клонов по 20 городам.
"""

from __future__ import annotations

import json
import logging
import re
import time

import requests
from bs4 import BeautifulSoup

from sources.base import Vacancy, has_stop_word, interleave_groups

logger = logging.getLogger(__name__)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

NSK_AREA_ID = 4
NSK_AREA_MARKERS = ("новосибирск", "бердск", "кольцово", "академгородок")

# (query, title_only, limit_q, period_days, area_id, work_format, professional_role)
PassSpec = tuple[str, bool, int, int, int | None, str | None, str | None]

HH_PRIORITY_HTML_PASSES: tuple[PassSpec, ...] = (
    # Удалёнка за 14 дней: все IT-разработчики (role=96), где внутри вакансии есть HTML / вёрстка / CSS / Tilda / Frontend
    ("HTML", False, 18, 14, None, "REMOTE", "96"),
    ("верстка", False, 18, 14, None, "REMOTE", "96"),
    ("CSS", False, 10, 14, None, "REMOTE", "96"),
    ("Tilda", False, 8, 14, None, "REMOTE", "96"),
    ("Frontend", False, 10, 14, None, "REMOTE", "96"),
    ("Junior Frontend", False, 10, 14, None, "REMOTE", "96"),
    # Удалёнка за 14 дней: контент-менеджеры / веб-мастера сайтов (role=3)
    ("HTML сайт", False, 8, 14, None, "REMOTE", "3"),
    ("Tilda сайт", False, 8, 14, None, "REMOTE", "3"),
    ("контент-менеджер", False, 8, 14, None, "REMOTE", "3"),
    # Удалёнка за 14 дней: no-code / Webflow
    ("Webflow", False, 6, 14, None, "REMOTE", None),
)

NSK_PRIORITY_PASSES: tuple[PassSpec, ...] = (
    # Новосибирск (любой формат: офис / гибрид / удалёнка) за 14 дней
    ("HTML", False, 10, 14, NSK_AREA_ID, None, "96"),
    ("верстка", False, 8, 14, NSK_AREA_ID, None, "96"),
    ("Tilda", False, 5, 14, NSK_AREA_ID, None, None),
    ("верстальщик", True, 4, 14, NSK_AREA_ID, None, None),
    ("веб-разработчик", True, 4, 14, NSK_AREA_ID, None, None),
    ("администратор сайта", True, 4, 14, NSK_AREA_ID, None, None),
    ("контент-менеджер сайта", True, 4, 14, NSK_AREA_ID, None, None),
    ("контент-менеджер", True, 5, 14, NSK_AREA_ID, None, None),
    ("Frontend", True, 5, 14, NSK_AREA_ID, None, "96"),
    ("Junior", False, 6, 14, NSK_AREA_ID, None, "96"),
)

ZARPLATA_PRIORITY_PASSES: tuple[PassSpec, ...] = (
    # Удалёнка за 14 дней (без шумных AI-запросов)
    ("HTML", False, 12, 14, None, "REMOTE", "96"),
    ("верстка", False, 12, 14, None, "REMOTE", "96"),
    ("CSS", False, 8, 14, None, "REMOTE", "96"),
    ("Frontend", False, 8, 14, None, "REMOTE", "96"),
    ("Tilda", False, 6, 14, None, "REMOTE", "96"),
)

ZARPLATA_NSK_PRIORITY_PASSES: tuple[PassSpec, ...] = (
    # Новосибирск (любой формат) за 14 дней
    ("HTML", False, 8, 14, NSK_AREA_ID, None, "96"),
    ("верстка", False, 8, 14, NSK_AREA_ID, None, "96"),
)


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


def _build_passes(
    source_name: str,
    queries: list[str],
    fulltext_queries: list[str] | None,
    max_items: int,
    remote_only: bool,
) -> list[PassSpec]:
    passes: list[PassSpec] = []
    if source_name == "hh":
        passes.extend(HH_PRIORITY_HTML_PASSES)
        if not remote_only:
            passes.extend(NSK_PRIORITY_PASSES)
    elif source_name == "zarplata":
        passes.extend(ZARPLATA_PRIORITY_PASSES)
        if not remote_only:
            passes.extend(ZARPLATA_NSK_PRIORITY_PASSES)

    per_query = max(4, (max_items + max(len(queries), 1) - 1) // max(len(queries), 1))
    for q in queries:
        if q:
            passes.append((q, True, per_query, 14, None, "REMOTE", None))

    # Полнотекстовые AI-маркеры ищем только внутри IT-роли 96 (чтобы не тянуть репетиторов и менеджеров Ozon)
    if source_name == "hh":
        for fq in (fulltext_queries or []):
            if fq:
                passes.append((fq, False, 5, 7, None, "REMOTE", "96"))

    if source_name == "zarplata" and not remote_only:
        for lq in ("верстальщик", "веб-разработчик", "администратор сайта", "контент-менеджер сайта"):
            passes.append((lq, True, 3, 14, NSK_AREA_ID, None, None))

    return passes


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


def _fetch_via_api(
    source_name: str,
    host: str,
    passes: list[PassSpec],
    access_token: str,
    stop_words: list[str],
) -> list[Vacancy] | None:
    headers = {
        "User-Agent": "VacancyRadarPortfolio/1.0 (https://github.com/nemnogoyounosti)",
        "Authorization": f"Bearer {access_token}",
    }
    groups: list[list[Vacancy]] = []
    seen_ids: set[str] = set()
    seen_company_titles: set[tuple[str, str]] = set()

    for query, title_only, limit_q, period_days, area_id, work_format, prof_role in passes:
        query_items: list[Vacancy] = []
        params: dict[str, str | int] = {
            "text": query,
            "per_page": 50,
            "order_by": "publication_time",
            "period": period_days,
        }
        if area_id is not None:
            params["area"] = area_id
        else:
            params["host"] = host
        if title_only:
            params["search_field"] = "name"
        if work_format == "REMOTE":
            params["schedule"] = "remote"
        elif work_format == "HYBRID":
            params["work_format"] = "HYBRID"
        if prof_role:
            params["professional_role"] = prof_role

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
            company = str((item.get("employer") or {}).get("name") or "Не указана").strip()
            area = (item.get("area") or {}).get("name") or "Не указан"

            if title_only and not _title_matches_query(title, query):
                continue
            if area_id == NSK_AREA_ID and not any(c in area.lower() for c in NSK_AREA_MARKERS):
                continue
            if stop_words and has_stop_word(title, stop_words):
                continue

            ct_key = (title.lower().replace("ё", "е"), company.lower().replace("ё", "е"))
            if ct_key in seen_company_titles:
                continue

            seen_ids.add(ext_id)
            seen_company_titles.add(ct_key)

            snippet = item.get("snippet") or {}
            desc = f"Требования: {snippet.get('requirement') or ''} Обязанности: {snippet.get('responsibility') or ''}".strip()
            schedule = (item.get("schedule") or {}).get("name") or ""
            work_fmt = ", ".join((wf.get("name") or "") for wf in (item.get("work_format") or []) if wf.get("name"))
            default_fmt = "Удалённо" if work_format == "REMOTE" else ("Гибрид" if work_format == "HYBRID" else "")
            fmt_label = work_fmt or schedule or default_fmt
            location = f"{area} ({fmt_label})" if fmt_label else area

            query_items.append(
                Vacancy(
                    source=source_name,
                    external_id=ext_id,
                    title=title,
                    company=company,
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
    passes: list[PassSpec],
    stop_words: list[str],
) -> list[Vacancy]:
    groups: list[list[Vacancy]] = []
    seen_ids: set[str] = set()
    seen_company_titles: set[tuple[str, str]] = set()

    for query, title_only, limit_q, period_days, area_id, work_format, prof_role in passes:
        query_items: list[Vacancy] = []
        params: dict[str, str | int] = {
            "text": query,
            "items_on_page": 50,
            "order_by": "publication_time",
            "search_period": period_days,
            "L_is_autosearch": "false",
        }
        if title_only:
            params["search_field"] = "name"
        if work_format == "REMOTE":
            params["schedule"] = "remote"
        elif work_format == "HYBRID":
            params["work_format"] = "HYBRID"
        if area_id is not None:
            params["area"] = area_id
            params["L_save_area"] = "true"
        if prof_role:
            params["professional_role"] = prof_role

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
            company = str((item.get("company") or {}).get("name") or "Не указана").strip()
            area = str((item.get("area") or {}).get("name") or "Не указан").strip()

            if title_only and not _title_matches_query(title, query):
                continue
            if area_id == NSK_AREA_ID and not any(c in area.lower() for c in NSK_AREA_MARKERS):
                continue
            if stop_words and has_stop_word(title, stop_words):
                continue

            # Защита от спам-клонов одной компании по 20 городам (например, Innovation Lab)
            ct_key = (title.lower().replace("ё", "е"), company.lower().replace("ё", "е"))
            if ct_key in seen_company_titles:
                continue

            seen_ids.add(ext_id)
            seen_company_titles.add(ct_key)

            url = str((item.get("links") or {}).get("desktop") or f"{web_base}/vacancy/{ext_id}")
            default_fmt = "Удалённо" if work_format == "REMOTE" else ("Гибрид" if work_format == "HYBRID" else "")
            fmt = _extract_ssr_work_format(item) or default_fmt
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
        time.sleep(0.18)

    return interleave_groups(groups)


def _fetch_hh_family(
    source_name: str,
    host: str,
    web_base: str,
    queries: list[str],
    fulltext_queries: list[str] | None = None,
    access_token: str = "",
    max_items: int = 120,
    remote_only: bool = False,
    stop_words: list[str] | None = None,
) -> list[Vacancy]:
    passes = _build_passes(source_name, queries, fulltext_queries, max_items, remote_only)
    sw = stop_words or []
    if access_token:
        api_res = _fetch_via_api(source_name, host, passes, access_token, sw)
        if api_res is not None:
            logger.info("%s (API): собрано %d вакансий", source_name, len(api_res))
            return api_res
        logger.info("%s: API вернул 403, переключаемся на SSR-режим.", source_name)

    ssr_res = _fetch_via_ssr(source_name, web_base, passes, sw)
    logger.info("%s (SSR): собрано %d вакансий", source_name, len(ssr_res))
    return ssr_res


def fetch_hh(
    queries: list[str],
    access_token: str = "",
    max_items: int = 120,
    remote_only: bool = False,
    fulltext_queries: list[str] | None = None,
    stop_words: list[str] | None = None,
) -> list[Vacancy]:
    return _fetch_hh_family(
        "hh", "hh.ru", "https://hh.ru", queries, fulltext_queries, access_token, max_items, remote_only, stop_words
    )


def fetch_zarplata(
    queries: list[str],
    access_token: str = "",
    max_items: int = 60,
    remote_only: bool = False,
    fulltext_queries: list[str] | None = None,
    stop_words: list[str] | None = None,
) -> list[Vacancy]:
    del fulltext_queries  # На Зарплате.ру полнотекстовые AI-запросы приносят нецелевой шум
    return _fetch_hh_family(
        "zarplata", "zarplata.ru", "https://www.zarplata.ru", queries, None, access_token, max_items, remote_only, stop_words
    )
