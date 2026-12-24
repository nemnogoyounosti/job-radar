"""Сборщик вакансий с vdhl.ru (раздел «Проекты и удалёнка») через RSS-фид с полным текстом."""

from __future__ import annotations

import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

import requests

from sources.base import (
    Vacancy,
    clean_html,
    compile_keyword_patterns,
    has_stop_word,
    matches_keywords,
)

logger = logging.getLogger(__name__)

VDHL_FEED_URL = "https://vdhl.ru/category/vacancy/freelance/feed/"
CONTENT_ENCODED_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


def _extract_external_id(guid: str, link: str) -> str:
    m = re.search(r"[?&]p=(\d+)", guid or "")
    if m:
        return m.group(1)
    path = urlparse(link or "").path.strip("/")
    if path:
        return path.split("/")[-1][:120]
    return hashlib.md5((link or guid or "").encode("utf-8")).hexdigest()[:12]


def fetch_vdhl(
    keywords: list[str],
    max_items: int = 30,
    pages: int = 3,
    stop_words: list[str] | None = None,
) -> list[Vacancy]:
    """Читает RSS-фид vdhl.ru/category/vacancy/freelance/feed/?paged=1..N и фильтрует по ключам и стоп-словам."""
    compiled = compile_keyword_patterns(keywords)
    results: list[Vacancy] = []
    seen_ids: set[str] = set()

    for page in range(1, max(1, pages) + 1):
        if len(results) >= max_items:
            break
        try:
            resp = requests.get(
                VDHL_FEED_URL,
                params={"paged": page},
                headers=BROWSER_HEADERS,
                timeout=15,
            )
            if not resp.ok:
                logger.warning("VDHL RSS (стр. %d): HTTP %d", page, resp.status_code)
                break
            root = ET.fromstring(resp.content)
        except Exception as exc:
            logger.warning("VDHL RSS (стр. %d): ошибка загрузки/парсинга (%s)", page, exc)
            break

        items = root.findall(".//item")
        if not items:
            break

        for it in items:
            if len(results) >= max_items:
                break
            title = re.sub(r"\s+", " ", (it.findtext("title") or "")).strip()
            link = (it.findtext("link") or "").strip()
            guid = (it.findtext("guid") or "").strip()
            pub_date = (it.findtext("pubDate") or "").strip()
            if not title or not link:
                continue

            ext_id = _extract_external_id(guid, link)
            if ext_id in seen_ids:
                continue

            if stop_words and has_stop_word(title, stop_words):
                continue

            raw_content = it.findtext(CONTENT_ENCODED_TAG) or it.findtext("description") or ""
            description = clean_html(raw_content, max_len=3200)
            if not matches_keywords(f"{title} {description}", compiled):
                continue

            seen_ids.add(ext_id)
            results.append(
                Vacancy(
                    source="vdhl",
                    external_id=ext_id,
                    title=title,
                    company="См. VDHL",
                    url=link,
                    salary="Не указана",
                    location="Удалённо / Проектная",
                    published_at=pub_date,
                    description=description,
                )
            )

        if page < pages:
            time.sleep(0.5)

    logger.info("VDHL: собрано %d подходящих вакансий", len(results))
    return results
