"""Сборщик вакансий с Хабр Карьеры (через публичный RSS)."""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

import requests

from sources.base import Vacancy, clean_html, interleave_groups

logger = logging.getLogger(__name__)

RSS_URL = "https://career.habr.com/vacancies/rss?q={query}&type=all"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; JobRadar/1.0)"}


def fetch_habr(queries: list[str], max_items: int = 15, remote_only: bool = False) -> list[Vacancy]:
    groups: list[list[Vacancy]] = []
    seen_urls: set[str] = set()
    per_query = max(4, (max_items + len(queries) - 1) // max(len(queries), 1))

    for query in queries:
        query_items: list[Vacancy] = []
        url = RSS_URL.format(query=quote_plus(query))
        if remote_only:
            url += "&remote=true"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=12)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as exc:
            logger.warning("Хабр Карьера: ошибка по запросу '%s': %s", query, exc)
            continue

        for item in root.findall("./channel/item"):
            if len(query_items) >= per_query:
                break
            link = (item.findtext("link") or "").strip()
            if not link or link in seen_urls:
                continue
            seen_urls.add(link)

            title = (item.findtext("title") or "").strip()
            desc = clean_html(item.findtext("description") or "")
            pub_date = (item.findtext("pubDate") or "").strip()
            author = (item.findtext("author") or "").strip() or "Не указана"

            # Извлекаем ID из ссылки вида https://career.habr.com/vacancies/1000123456
            ext_id = link.rstrip("/").split("/")[-1]
            query_items.append(
                Vacancy(
                    source="habr",
                    external_id=ext_id,
                    title=title,
                    company=author,
                    url=link,
                    salary="См. описание",
                    location="Удалённо / РФ" if remote_only else "РФ",
                    published_at=pub_date,
                    description=desc,
                )
            )
        if query_items:
            groups.append(query_items)

    results = interleave_groups(groups)
    logger.info("Хабр Карьера: собрано %d вакансий", len(results))
    return results
