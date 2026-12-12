"""Сборщик вакансий из открытых Telegram-каналов (через публичную веб-версию t.me/s/).

Опрашивает все каналы параллельно (ThreadPoolExecutor), чтобы даже 25–35 каналов
проверялись за несколько секунд, и берёт свежие подходящие посты с каждого канала.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

from sources.base import Vacancy, compile_keyword_patterns, matches_keywords, normalize_text

logger = logging.getLogger(__name__)

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# Маркеры того, что пост — именно вакансия или заказ, а не статья/реклама
JOB_MARKERS = (
    "ваканс",
    "#вакансия",
    "#job",
    "#работа",
    "ищем",
    "ищу ",
    "требуется",
    "нужен ",
    "нужна ",
    "вилка",
    "зарплат",
    "резюме",
    "отклик",
    "оклад",
    "удалён",
    "удален",
    "компания",
    "проект",
    "₽",
    "руб",
    "$",
)


def _extract_title(text: str) -> str:
    """Берёт первую содержательную строку поста как заголовок вакансии."""
    for line in text.splitlines():
        clean = re.sub(r"\s+", " ", line).strip(" •-—#*🔥⚡🚀💼📌")
        if len(clean) >= 6:
            return clean[:120]
    return text[:100].strip() or "Вакансия из Telegram"


def _fetch_single_channel(
    channel: str,
    compiled_keywords: tuple[list[re.Pattern[str]], list[str]],
    max_per_channel: int = 6,
) -> list[Vacancy]:
    url = f"https://t.me/s/{channel}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        resp.raise_for_status()
    except Exception as exc:
        logger.debug("Telegram @%s: ошибка загрузки: %s", channel, exc)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    wraps = soup.select(".tgme_widget_message_wrap")
    found: list[Vacancy] = []

    for wrap in reversed(wraps):
        if len(found) >= max_per_channel:
            break
        msg_el = wrap.select_one(".tgme_widget_message")
        text_el = wrap.select_one(".tgme_widget_message_text")
        if not msg_el or not text_el:
            continue

        post_id = str(msg_el.get("data-post") or "").strip()
        if not post_id:
            continue

        raw_text = text_el.get_text(separator="\n", strip=True)
        if len(raw_text) < 40:
            continue

        low = normalize_text(raw_text)
        if not any(marker in low for marker in JOB_MARKERS):
            continue
        if not matches_keywords(raw_text, compiled_keywords):
            continue

        time_el = wrap.select_one("time")
        published_at = str(time_el.get("datetime") or "") if time_el else ""
        post_url = f"https://t.me/{post_id}"

        found.append(
            Vacancy(
                source=f"tg:@{channel}",
                external_id=post_id.replace("/", "_"),
                title=_extract_title(raw_text),
                company=f"Telegram @{channel}",
                url=post_url,
                salary="См. пост",
                location="Удалённо / см. пост",
                published_at=published_at,
                description=raw_text[:2500],
            )
        )
    return found


def fetch_telegram_channels(
    channels: list[str],
    queries: list[str],
    max_items: int = 120,
    max_per_channel: int = 6,
) -> list[Vacancy]:
    """Параллельно парсит последние посты всех открытых Telegram-каналов."""
    if not channels:
        return []

    compiled_keywords = compile_keyword_patterns(queries)

    results: list[Vacancy] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_fetch_single_channel, ch, compiled_keywords, max_per_channel): ch
            for ch in channels
        }
        for fut in as_completed(futures):
            try:
                results.extend(fut.result())
            except Exception as exc:
                logger.debug("Telegram worker error: %s", exc)

    results = results[:max_items]
    logger.info("Telegram-каналы (%d шт.): собрано %d вакансий", len(channels), len(results))
    return results
