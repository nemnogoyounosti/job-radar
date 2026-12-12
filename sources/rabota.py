"""Сборщик вакансий с Работа.ру (публичный SSR-поиск)."""

from __future__ import annotations

import logging
import re
import time

import requests
from bs4 import BeautifulSoup

from sources.base import Vacancy, interleave_groups

logger = logging.getLogger(__name__)

SEARCH_URL = "https://www.rabota.ru/vacancy/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}


def fetch_rabota(queries: list[str], max_items: int = 15, remote_only: bool = False) -> list[Vacancy]:
    groups: list[list[Vacancy]] = []
    seen_ids: set[str] = set()
    per_query = max(4, (max_items + len(queries) - 1) // max(len(queries), 1))

    for query in queries:
        query_items: list[Vacancy] = []
        params = {"query": query, "sort": "relevance"}
        if remote_only:
            params["remote"] = "true"

        try:
            resp = requests.get(SEARCH_URL, params=params, headers=HEADERS, timeout=15)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
        except Exception as exc:
            logger.warning("Работа.ру: ошибка по запросу '%s': %s", query, exc)
            continue

        links = soup.find_all("a", href=re.compile(r"/vacancy/\d+"))
        for link in links:
            if len(query_items) >= per_query:
                break
            href = str(link.get("href") or "")
            m = re.search(r"/vacancy/(\d+)", href)
            if not m:
                continue
            ext_id = m.group(1)
            if ext_id in seen_ids:
                continue

            title = link.get_text(" ", strip=True)
            if len(title) < 4:
                continue
            seen_ids.add(ext_id)

            card = link.find_parent("article") or link.parent.parent
            card_text = card.get_text(" | ", strip=True) if card else title
            clean_url = f"https://www.rabota.ru/vacancy/{ext_id}/"

            query_items.append(
                Vacancy(
                    source="rabota",
                    external_id=ext_id,
                    title=title[:150],
                    company="См. Работа.ру",
                    url=clean_url,
                    salary="См. описание",
                    location="Удалённо / РФ" if remote_only else "РФ",
                    published_at="",
                    description=card_text[:2000],
                )
            )
        if query_items:
            groups.append(query_items)
        time.sleep(0.2)

    results = interleave_groups(groups)
    logger.info("Работа.ру: собрано %d вакансий", len(results))
    return results
